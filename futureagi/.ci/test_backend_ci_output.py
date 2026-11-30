"""Guard backend suite selection and what the workflow reports about each run."""

import configparser
import json
import os
import pathlib
import re
import shlex
import subprocess
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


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
        self.assertIn('legs main pytest "not metrics" 45 "$SPLITS"', changes)
        self.assertIn('legs metrics metrics metrics 50 "$METRICS_SPLITS"', changes)
        self.assertIn("metrics: ${{ steps.filter.outputs.metrics }}", changes)
        job = self.workflow.split("  test:\n", 1)[1].split("\n  saml-multiworker:", 1)[
            0
        ]
        self.assertIn("matrix: ${{ fromJSON(needs.changes.outputs.shards) }}", job)
        self.assertIn("timeout-minutes: ${{ matrix.timeout }}", job)
        for prefix in ("junit-results-", "timing-data-"):
            self.assertIn(
                f"name: {prefix}${{{{ matrix.suite }}}}-${{{{ matrix.group }}}}", job
            )
        gate = self.workflow.split("  backend-tests:\n", 1)[1]
        self.assertIn("        test,\n", gate.split("    if:", 1)[0])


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
        self.assertIn(
            'python3 -I futureagi/.ci/cloud_suite_report.py "$RUNNER_TEMP" '
            '.github/ee-overlay-failure-ceiling.txt >> "$GITHUB_STEP_SUMMARY"',
            self.job,
        )
        self.assertIn("CLOUD_DEPLOYMENT: DEV", self.job)
        self.assertIn("--ds=cloud_test_settings --create-db", self.job)
        self.assertIn("cloud_test_settings", self.job)
        self.assertIn("Cloud routes reachable", self.job)
        self.assertIn("-p collected_ids", self.job)
        self.assertIn(f" ee/cloud/tests > {os.devnull} 2>&1\n", self.job)
        self.assertNotIn("continue-on-error", self.job)
        self.assertNotIn("upload-artifact", self.job)

    def run_report(self, root):
        return subprocess.run(
            [
                "python3",
                "-I",
                ROOT / "futureagi/.ci/cloud_suite_report.py",
                root,
                root / "ceiling",
            ],
            capture_output=True,
            text=True,
        )

    def receipts(self, root):
        import hashlib

        rows = []
        for module, status in (
            ("retention", "passed"),
            ("bad", "failed"),
            ("other", "runtime-skip"),
        ):
            node = f"ee/cloud/tests/test_{module}.py::test_PRIVATE"
            call = ["call", status]
            if status == "runtime-skip":
                call.append("PRIVATE fixture detail")
            rows.append(
                [
                    hashlib.sha256(node.encode()).hexdigest(),
                    node,
                    [["setup", "passed"], call, ["teardown", "passed"]],
                ]
            )
        (root / "cloud-ids.txt").write_text(
            "".join(f"{key[:24]} {node}\n" for key, node, _ in rows)
        )
        (root / "cloud-terminal.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows)
        )
        (root / "cloud-exit.txt").write_text("1\n")
        (root / "ceiling").write_text("1\n")
        return rows

    def test_summary_reports_only_counts_and_failing_modules_at_both_ceilings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.receipts(root)
            for ceiling in (1, 0):
                (root / "ceiling").write_text(str(ceiling))
                result = self.run_report(root)
                self.assertEqual(result.returncode, 0 if ceiling else 1)
                self.assertEqual(result.stderr, result.stdout)
                self.assertEqual(
                    result.stdout,
                    textwrap.dedent(f"""\
                        Extended overlay: 3 collected, 1 passed, 1 failed, 1 skipped (1 retention).

                        Failing modules:
                        - `ee/cloud/tests/test_bad.py`

                        Failure ceiling: {ceiling}.
                        """),
                )

    def test_setup_skip_and_teardown_error_are_distinct_item_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            rows = self.receipts(root)
            rows[1][2] = [["setup", "declared-skip"], ["teardown", "passed"]]
            for status, exit_code, expected in (
                ("passed", 0, "0 failed, 2 skipped"),
                ("failed", 1, "1 failed, 1 skipped"),
            ):
                with self.subTest(status=status):
                    rows[-1][2][-1] = ["teardown", status]
                    (root / "cloud-terminal.jsonl").write_text(
                        "".join(json.dumps(row) + "\n" for row in rows)
                    )
                    (root / "cloud-exit.txt").write_text(str(exit_code))
                    result = self.run_report(root)
                    self.assertEqual(result.returncode, 0)
                    self.assertIn(expected, result.stdout)

    def test_invalid_or_incomplete_receipts_fail_without_disclosure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for defect in (
                "empty",
                "zero retention",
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
                "bad ceiling",
                "bad json",
            ):
                with self.subTest(defect=defect):
                    rows = self.receipts(root)
                    if defect == "empty":
                        rows.clear()
                        (root / "cloud-ids.txt").write_text("")
                    elif defect == "zero retention":
                        rows[0][2][1][1] = "failed"
                        (root / "ceiling").write_text("2")
                    elif defect == "deselected":
                        rows.pop()
                    elif defect == "duplicate":
                        rows[-1] = rows[1]
                    elif defect == "duplicate inventory":
                        inventory = root / "cloud-ids.txt"
                        inventory.write_text(inventory.read_text() * 2)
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
                        rows[1][1] = original.replace("test_bad", "../PRIVATE")
                        inventory = root / "cloud-ids.txt"
                        inventory.write_text(
                            inventory.read_text().replace(original, rows[1][1])
                        )
                    elif defect in ("exit mismatch", "crash"):
                        (root / "cloud-exit.txt").write_text(
                            "0" if defect == "exit mismatch" else "2"
                        )
                    elif defect == "missing exit":
                        (root / "cloud-exit.txt").unlink()
                    elif defect == "bad ceiling":
                        (root / "ceiling").write_text("-1")
                    terminal = root / "cloud-terminal.jsonl"
                    terminal.write_text(
                        "PRIVATE"
                        if defect == "bad json"
                        else "".join(json.dumps(row) + "\n" for row in rows)
                    )
                    result = self.run_report(root)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stderr, result.stdout)
                    if defect not in {"empty", "zero retention", "bad ceiling"}:
                        self.assertEqual(
                            result.stdout,
                            "Extended overlay: missing, invalid or incomplete run receipts.\n",
                        )
                    self.assertNotRegex(result.stdout, "PRIVATE|::|Traceback")


if __name__ == "__main__":
    unittest.main()
