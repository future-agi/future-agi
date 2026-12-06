"""Guard backend suite selection and what the workflow reports about each run."""

import configparser
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))


class BackendOutputTest(unittest.TestCase):
    def test_shard_keeps_compact_progress_and_full_failure_reporting(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        shard = workflow.split("      - name: Run shard\n", 1)[1].split(
            "      - name:", 1
        )[0]
        command = re.search(r"\buv run pytest ([^\n]+)", shard)
        self.assertIsNotNone(command)
        args = shlex.split(command.group(1).removesuffix("\\").strip())
        # pytest.ini already adds -v. The existing 1 MiB body parametrization
        # turns extra verbosity into an enormous progress line, not more tests.
        self.assertIn("-q", args)
        self.assertFalse(
            any(
                re.fullmatch(r"-v+|--verbose|--verbosity(?:=.*)?", arg) for arg in args
            ),
            args,
        )
        self.assertIn("-ra", args)
        self.assertIn("--junitxml=junit-${{ matrix.group }}.xml", shard)


class MetricsShardTest(unittest.TestCase):
    """The Metrics suite runs in its own legs of the shard job, never twice."""

    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()

    def test_every_shard_keeps_pytest_ini_markers_and_adds_its_suite_term(self):
        ini = configparser.ConfigParser(interpolation=None)
        ini.read(ROOT / "futureagi/pytest.ini")
        addopts = ini["pytest"]["addopts"]
        markers = re.search(r'-m "([^"]+)"', addopts).group(1)
        self.assertIn(f'  PYTEST_MARKERS: "{markers}"\n', self.workflow)
        registered = [
            line.split(":", 1)[0].strip()
            for line in ini["pytest"]["markers"].splitlines()
        ]
        self.assertIn("metrics", registered)  # --strict-markers
        self.assertIn("agentic_eval", registered)
        shard = self.workflow.split("      - name: Run shard\n", 1)[1].split(
            "      - name:", 1
        )[0]
        self.assertIn('-m "($PYTEST_MARKERS) and $SUITE_MARKERS"', shard)
        self.assertIn('--splits "$SUITE_SPLITS"', shard)
        # An unplanned empty leg is a failure, not an accepted exit code.
        self.assertNotIn("set +e", shard)
        self.assertNotIn("exit 0", shard)

    def test_the_matrix_has_complementary_suites_with_distinct_artifacts(self):
        changes = self.workflow.split("  changes:\n", 1)[1].split(
            "\n  update-safety:", 1
        )[0]
        self.assertIn(
            'legs main pytest "not metrics and not agentic_eval" 60 "$SPLITS"',
            changes,
        )
        self.assertIn('legs metrics metrics metrics 50 "$METRICS_SPLITS"', changes)
        self.assertIn(
            'legs agentic_eval "agentic eval" agentic_eval 30 "$AGENTIC_EVAL_SPLITS"',
            changes,
        )
        self.assertIn("metrics: ${{ steps.filter.outputs.metrics }}", changes)
        self.assertIn("agentic_eval: ${{ steps.filter.outputs.backend }}", changes)
        job = self.workflow.split("  test:\n", 1)[1].split("\n  saml-multiworker:", 1)[
            0
        ]
        self.assertIn("matrix: ${{ fromJSON(needs.changes.outputs.test_matrix) }}", job)
        self.assertIn("timeout-minutes: ${{ matrix.timeout }}", job)
        for prefix in ("junit-results-", "timing-data-"):
            self.assertIn(
                f"name: {prefix}${{{{ matrix.suite }}}}-${{{{ matrix.group }}}}", job
            )
        gate = self.workflow.split("  backend-tests:\n", 1)[1]
        self.assertIn("        test,\n", gate.split("    if:", 1)[0])

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_isolated_legs_run_but_do_not_claim_the_shared_inventory(self):
        planner = self.workflow.split("      - id: shards\n", 1)[1]
        script = textwrap.dedent(
            planner.split("        run: |\n", 1)[1].split("\n  update-safety:", 1)[0]
        )
        for backend, expected in [("false", 0), ("true", 42)]:
            with (
                self.subTest(backend=backend),
                tempfile.TemporaryDirectory() as root,
            ):
                output = pathlib.Path(root) / "output"
                subprocess.run(
                    ["bash", "-ec", script],
                    check=True,
                    env={
                        **os.environ,
                        "GITHUB_OUTPUT": str(output),
                        "BACKEND": backend,
                        "METRICS": backend,
                        "AGENTIC_EVAL": backend,
                        "SPLITS": "24",
                        "METRICS_SPLITS": "16",
                        "AGENTIC_EVAL_SPLITS": "2",
                    },
                )
                matrices = dict(
                    line.split("=", 1) for line in output.read_text().splitlines()
                )
                shards = json.loads(matrices["matrix"])["include"]
                legs = json.loads(matrices["test_matrix"])["include"]
                self.assertEqual(len(shards), expected)
                self.assertEqual([leg for leg in legs if "module" not in leg], shards)
                self.assertEqual(
                    {leg["group"] for leg in legs if "module" in leg},
                    {"imports-review", "combined-review"} if expected else set(),
                )


class EvaluatorJobTest(unittest.TestCase):
    def test_standalone_evaluator_suite_is_a_required_backend_dependency(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        gate = workflow.split("  backend-tests:\n", 1)[1]
        needs = gate.split("    needs:\n", 1)[1].split("    if:", 1)[0]
        self.assertIn("agentic-eval,", needs)

    def test_evaluator_job_keeps_its_own_root_and_backend_working_directory(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        job = workflow.split("  agentic-eval:\n", 1)[1].split("  slim-smoke:\n", 1)[0]
        self.assertIn("working-directory: futureagi", job)
        self.assertIn("uv sync --frozen --extra dev", job)
        self.assertIn(
            "-c agentic_eval/pytest.ini --confcutdir=agentic_eval agentic_eval", job
        )
        self.assertIn("--junitxml=agentic-eval-junit.xml", job)
        self.assertNotIn("continue-on-error:", job)
        self.assertNotIn("--ignore=", job)


class CloudTestUrlconfIsolationTest(unittest.TestCase):
    def test_ci_urlconf_is_not_selectable_by_application_settings(self):
        ci = ROOT / "futureagi/.ci"
        self.assertTrue((ci / "cloud_test_urls.py").is_file())
        self.assertTrue((ci / "cloud_test_settings.py").is_file())
        from test_cloud_urlconf_isolation import public_files

        for path in public_files():
            if path.suffix != ".py" or ROOT / "futureagi" not in path.parents:
                continue
            if ci in path.parents:
                continue
            text = path.read_text()
            # Report only a public filename, never the contents of a module.
            self.assertFalse("cloud_test_urls" in text, path)
            self.assertFalse("cloud_test_settings" in text, path)


class ExtendedOverlayTest(unittest.TestCase):
    def setUp(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        _, marker, rest = workflow.partition("\n  extended-overlay:\n")
        self.assertTrue(marker, "missing cloud suite job")
        self.job = re.split(r"\n  [\w-]+:\n", rest, maxsplit=1)[0]
        self.gate = workflow.split("\n  backend-tests:\n")[1]

    def test_internal_backend_runs_select_the_whole_directory(self):
        self.assertIn(
            "    if: needs.changes.outputs.backend == 'true' && needs.changes.outputs.internal == 'true'\n",
            self.job,
        )
        self.assertNotIn("        extended-overlay,\n", self.gate.split("    if:")[0])
        self.assertIn('-m ""', self.job)
        command = self.job.replace("\\\n", " ")
        self.assertRegex(
            command,
            r'python3 -I futureagi/\.ci/cloud_suite_report\.py "\$RUNNER_TEMP"\s+'
            r"\.github/ee-overlay-known-failures\.txt\s+"
            r"\.github/ee-overlay-collected-floor\.txt\s+"
            r'\.github/ee-overlay-expected-modules\.txt >> "\$GITHUB_STEP_SUMMARY"',
        )
        self.assertIn(
            'if [[ "$GITHUB_EVENT_NAME" == push && "$GITHUB_REF" == refs/heads/main ]]; then\n'
            "            exec 2>/dev/null\n",
            self.job,
        )
        self.assertIn("CLOUD_DEPLOYMENT: DEV", self.job)
        self.assertIn("--ds=cloud_test_settings --create-db", self.job)
        self.assertIn("cloud_test_settings", self.job)
        self.assertIn("Cloud routes reachable", self.job)
        self.assertIn("-p collected_ids --ci-full-nodeids", self.job)
        self.assertIn(f" ee/cloud/tests > {os.devnull} 2>&1\n", self.job)
        self.assertNotIn("continue-on-error", self.job)
        self.assertNotIn("upload-artifact", self.job)

    def test_bootstrap_is_removed_when_calibration_lands(self):
        present = [
            (ROOT / ".github" / f"ee-overlay-{name}.txt").is_file()
            for name in ("known-failures", "collected-floor", "expected-modules")
        ]
        self.assertEqual(
            any(present), all(present), "land all calibration files together"
        )
        if all(present):
            self.assertNotIn("OVERLAY_BOOTSTRAP:", self.job)
        else:
            self.assertIn('OVERLAY_BOOTSTRAP: "1"', self.job)


class CloudSuiteReportTest(unittest.TestCase):
    COUNTS = (
        "Extended overlay: 3 collected, 1 passed, 1 failed, 1 skipped (1 retention).\n"
    )
    INVALID_RECEIPT = "Extended overlay: missing, invalid or incomplete run receipts.\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.inventory = self.root / "cloud-ids.txt"
        self.terminal = self.root / "cloud-terminal.jsonl"
        self.exit_status = self.root / "cloud-exit.txt"
        self.known = self.root / "known-failures"
        self.floor = self.root / "collected-floor"
        self.modules = self.root / "expected-modules"
        self.rows = [
            self.row("retention", "passed"),
            self.row("PRIVATE_bad", "failed"),
            self.row("PRIVATE_other", "runtime-skip"),
        ]
        self.write_receipts(self.rows)
        self.write_hashes(self.known, [self.rows[1][1]])
        self.write_hashes(self.modules, self.module_names(self.rows))
        self.floor.write_text("3\n")

    @staticmethod
    def row(module, status, case="test_PRIVATE"):
        node = f"ee/cloud/tests/test_{module}.py::{case}"
        call = ["call", status]
        if status == "runtime-skip":
            call.append("PRIVATE fixture detail")
        return [
            hashlib.sha256(node.encode()).hexdigest(),
            node,
            [["setup", "passed"], call, ["teardown", "passed"]],
        ]

    @staticmethod
    def module_names(rows):
        return {node.split("::", 1)[0] for _, node, _ in rows}

    @staticmethod
    def digest(value):
        from cloud_suite_report import SALT

        return hashlib.sha256((SALT + value).encode()).hexdigest()

    def write_hashes(self, path, values):
        path.write_text("".join(f"{key}\n" for key in sorted(map(self.digest, values))))

    def write_terminal(self, rows):
        self.terminal.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def write_receipts(self, rows, exit_code=1):
        self.inventory.write_text(
            "".join(f"{key[:24]} {node}\n" for key, node, _ in rows)
        )
        self.write_terminal(rows)
        self.exit_status.write_text(f"{exit_code}\n")

    def run_report(self, **context):
        env = os.environ.copy()
        for name in ("OVERLAY_BOOTSTRAP", "GITHUB_EVENT_NAME", "GITHUB_REF"):
            env.pop(name, None)
        result = subprocess.run(
            [
                "python3",
                "-I",
                ROOT / "futureagi/.ci/cloud_suite_report.py",
                self.root,
                self.known,
                self.floor,
                self.modules,
            ],
            env=env | context,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stderr, result.stdout)
        self.assertNotRegex(
            result.stdout, r"PRIVATE|::|Traceback|ee/cloud/tests/|test_retention\.py"
        )
        return result

    def assert_report(self, result, code, output):
        self.assertEqual(result.returncode, code)
        self.assertEqual(result.stdout, output)

    def test_known_failure_passes_with_counts_only(self):
        self.assert_report(self.run_report(), 0, self.COUNTS)

    def test_unknown_failure_fails_with_empty_known_failures(self):
        self.known.write_text("")
        key = self.digest(self.rows[1][1])
        self.assert_report(
            self.run_report(), 1, self.COUNTS + f"Unknown failure: {key}\n"
        )

    def test_swapped_failure_fails_even_at_equal_count(self):
        fixed = self.digest(self.rows[1][1])
        self.rows[1] = self.row("PRIVATE_bad", "failed", "test_PRIVATE_new")
        self.write_receipts(self.rows)
        unknown = self.digest(self.rows[1][1])
        self.assert_report(
            self.run_report(),
            1,
            self.COUNTS
            + f"Unknown failure: {unknown}\nfixed: remove its line: {fixed}\n",
        )

    def test_listed_failure_now_passing_requires_removing_its_hash(self):
        self.rows[1][2][1][1] = "passed"
        self.write_receipts(self.rows, exit_code=0)
        key = self.digest(self.rows[1][1])
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("2 passed, 0 failed", result.stdout)
        self.assertIn(f"fixed: remove its line: {key}\n", result.stdout)

    def test_empty_known_failures_passes_only_when_no_tests_failed(self):
        self.rows[1][2][1][1] = "passed"
        self.write_receipts(self.rows, exit_code=0)
        self.known.write_text("")
        self.assert_report(
            self.run_report(),
            0,
            "Extended overlay: 3 collected, 2 passed, 0 failed, 1 skipped (1 retention).\n",
        )

    def test_collected_floor_still_applies_when_failures_fell(self):
        self.rows[1][2][1][1] = "passed"
        self.write_receipts(self.rows, exit_code=0)
        self.known.write_text("")
        self.floor.write_text("4\n")
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("0 failed", result.stdout)
        self.assertIn("collected count below floor (3 < 4)", result.stdout)

    def test_missing_collected_module_fails_even_when_floor_met(self):
        self.rows[-1] = self.row("PRIVATE_new", "passed")
        self.write_receipts(self.rows)
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("3 collected", result.stdout)
        self.assertIn("expected modules missing: 1", result.stdout)

    def test_additional_module_does_not_break_module_guard(self):
        self.write_receipts(self.rows + [self.row("PRIVATE_new", "passed")])
        self.assert_report(
            self.run_report(),
            0,
            "Extended overlay: 4 collected, 2 passed, 1 failed, 1 skipped (1 retention).\n",
        )

    def test_bootstrap_ignores_calibration_and_emits_sorted_full_id_hashes(self):
        self.known.write_text("PRIVATE malformed calibration\n")
        self.floor.unlink()
        self.modules.unlink()
        prefix = "test_PRIVATE[" + "x" * 300
        failed = [self.row("PRIVATE_bad", "failed", prefix + suffix) for suffix in "ab"]
        failed.sort(key=lambda row: self.digest(row[1]), reverse=True)
        rows = [self.rows[0], *failed, self.rows[2]]
        self.write_receipts(rows)
        failures = "".join(f"{self.digest(row[1])}\n" for row in reversed(failed))
        module_hashes = sorted(map(self.digest, self.module_names(rows)))
        modules = "".join(f"{key}\n" for key in module_hashes)
        self.assert_report(
            self.run_report(OVERLAY_BOOTSTRAP="1"),
            0,
            "Extended overlay: 4 collected, 1 passed, 2 failed, 1 skipped (1 retention).\n"
            f"BEGIN KNOWN FAILURES\n{failures}END KNOWN FAILURES\n"
            f"BEGIN EXPECTED MODULES\n{modules}END EXPECTED MODULES\n",
        )

    def test_bootstrap_rejects_truncated_failing_nodeid(self):
        row = self.row("PRIVATE_bad", "failed", "test_PRIVATE" + "x" * 300)
        row[1] = row[1][:300]  # Keep the digest of the original, full nodeid.
        self.rows[1] = row
        self.write_receipts(self.rows)
        self.assert_report(
            self.run_report(OVERLAY_BOOTSTRAP="1"),
            1,
            self.COUNTS
            + "Extended overlay: failing test identity could not be verified.\n",
        )

    def test_bootstrap_still_requires_valid_receipts(self):
        self.terminal.write_text("PRIVATE invalid json")
        self.assert_report(
            self.run_report(OVERLAY_BOOTSTRAP="1"), 1, self.INVALID_RECEIPT
        )

    def test_zero_collection_and_zero_retention_fail_even_in_bootstrap(self):
        self.rows[0][2][1][1] = "failed"
        self.write_hashes(self.known, [row[1] for row in self.rows[:2]])
        for rows, status, diagnostic in (
            (self.rows, 1, "no retention tests passed"),
            ([], 0, "no tests collected"),
        ):
            self.write_receipts(rows, exit_code=status)
            for context in ({}, {"OVERLAY_BOOTSTRAP": "1"}):
                with self.subTest(collected=len(rows), context=context):
                    result = self.run_report(**context)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(diagnostic, result.stdout)
                    self.assertNotIn("BEGIN", result.stdout)

    def test_main_push_reports_unknown_failure_without_calibration_or_hashes(self):
        self.known.unlink()
        self.floor.unlink()
        self.modules.unlink()
        for bootstrap in ("", "1"):
            with self.subTest(bootstrap=bootstrap):
                self.assert_report(
                    self.run_report(
                        GITHUB_EVENT_NAME="push",
                        GITHUB_REF="refs/heads/main",
                        OVERLAY_BOOTSTRAP=bootstrap,
                    ),
                    0,
                    self.COUNTS,
                )

    def test_main_push_reports_guards_and_invalid_receipts_without_failing(self):
        context = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}
        self.write_receipts([], exit_code=0)
        self.assert_report(
            self.run_report(**context),
            0,
            "Extended overlay: 0 collected, 0 passed, 0 failed, 0 skipped (0 retention).\n"
            "Extended overlay: no tests collected.\n"
            "Extended overlay: no retention tests passed.\n",
        )
        self.exit_status.unlink()
        self.assert_report(self.run_report(**context), 0, self.INVALID_RECEIPT)

    def test_report_only_requires_main_push_or_explicit_bootstrap(self):
        self.known.unlink()
        for context in (
            {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/dev"},
            {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/heads/main"},
            {"OVERLAY_BOOTSTRAP": "true"},
        ):
            with self.subTest(context=context):
                self.assertEqual(self.run_report(**context).returncode, 1)

    def test_enforcement_requires_all_calibration_files(self):
        for path in (self.known, self.floor, self.modules):
            with self.subTest(path=path.name):
                data = path.read_bytes()
                path.unlink()
                self.assert_report(
                    self.run_report(),
                    1,
                    self.COUNTS
                    + "Extended overlay: missing or invalid calibration files.\n",
                )
                path.write_bytes(data)

    def test_calibration_hash_lists_require_canonical_sorted_unique_lines(self):
        low, high = b"a" * 64, b"b" * 64
        for path in (self.known, self.modules):
            data = path.read_bytes()
            for invalid in (
                low + b"\n" + low + b"\n",  # Duplicate.
                high + b"\n" + low + b"\n",  # Unsorted.
                low,  # Missing line terminator.
                low + b"\n\n",
                high + b"\r\n",
                low + b" \n",
                low.upper() + b"\n",
                low[:-1] + b"\n",
                b"# PRIVATE\n",
            ):
                with self.subTest(path=path.name, invalid=invalid):
                    path.write_bytes(invalid)
                    result = self.run_report()
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("missing or invalid calibration files", result.stdout)
            path.write_bytes(data)

    def test_calibration_requires_positive_floor_and_nonempty_modules(self):
        for invalid in ("", "-1", "0\n", "3\n4", "PRIVATE"):
            with self.subTest(floor=invalid):
                self.floor.write_text(invalid)
                result = self.run_report()
                self.assertEqual(result.returncode, 1)
                self.assertIn("missing or invalid calibration files", result.stdout)
        self.floor.write_text("3\n")
        self.modules.write_text("")
        result = self.run_report()
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing or invalid calibration files", result.stdout)

    def test_setup_skip_and_teardown_error_are_distinct_item_outcomes(self):
        self.rows[1][2] = [["setup", "declared-skip"], ["teardown", "passed"]]
        for status, exit_code, expected in (
            ("passed", 0, "0 failed, 2 skipped"),
            ("failed", 1, "1 failed, 1 skipped"),
        ):
            with self.subTest(status=status):
                self.rows[-1][2][-1] = ["teardown", status]
                self.write_receipts(self.rows, exit_code=exit_code)
                self.write_hashes(self.known, [self.rows[-1][1]] if exit_code else [])
                result = self.run_report()
                self.assertEqual(result.returncode, 0)
                self.assertIn(expected, result.stdout)

    def test_invalid_or_incomplete_receipts_fail_without_disclosure(self):
        for defect in (
            "deselected",
            "duplicate",
            "duplicate inventory",
            "unknown key",
            "wrong node",
            "incomplete",
            "unknown status",
            "unsafe module",
            "exit mismatch",
            "crash",
            "missing exit",
            "bad json",
        ):
            with self.subTest(defect=defect):
                rows = json.loads(json.dumps(self.rows))
                self.write_receipts(rows)
                if defect == "deselected":
                    rows.pop()
                elif defect == "duplicate":
                    rows[-1] = rows[1]
                elif defect == "duplicate inventory":
                    self.inventory.write_text(self.inventory.read_text() * 2)
                elif defect == "unknown key":
                    rows[-1][0] = "0" * 64
                elif defect == "wrong node":
                    rows[-1][1] = rows[1][1]
                elif defect == "incomplete":
                    rows[-1][2].pop()
                elif defect == "unknown status":
                    rows[-1][2][1] = ["call", "PRIVATE"]
                elif defect == "unsafe module":
                    original = rows[1][1]
                    rows[1][1] = original.replace("test_PRIVATE_bad", "../PRIVATE")
                    self.inventory.write_text(
                        self.inventory.read_text().replace(original, rows[1][1])
                    )
                elif defect in ("exit mismatch", "crash"):
                    self.exit_status.write_text(
                        "0" if defect == "exit mismatch" else "2"
                    )
                elif defect == "missing exit":
                    self.exit_status.unlink()
                self.write_terminal(rows)
                if defect == "bad json":
                    self.terminal.write_text("PRIVATE")
                self.assert_report(self.run_report(), 1, self.INVALID_RECEIPT)


if __name__ == "__main__":
    unittest.main()
