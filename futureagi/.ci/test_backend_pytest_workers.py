"""Backend CI's pytest worker switch: BACKEND_PYTEST_WORKERS and the ci:xdist label."""

import importlib.util
import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = (ROOT / ".github/workflows/backend-ci.yml").read_text(encoding="utf-8")


def step(name):
    return WORKFLOW.split(f"      - name: {name}\n", 1)[1].split("      - ", 1)[0]


def script(name):
    return textwrap.dedent(step(name).split("        run: |\n", 1)[1])


class WorkerCountTest(unittest.TestCase):
    def count(self, requested, label=""):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "out"
            result = subprocess.run(
                ["bash", "-ec", script("Pick the pytest workers per shard")],
                env={
                    "PATH": os.environ["PATH"],
                    "REQUESTED": requested,
                    "LABEL": label,
                    "GITHUB_OUTPUT": str(out),
                },
                capture_output=True,
                text=True,
                check=True,
            )
            lines = out.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        return lines[0], result.stdout

    def test_unset_zero_and_one_run_one_process(self):
        for requested in ("", "0", "1", "00"):
            with self.subTest(requested=requested):
                self.assertEqual(self.count(requested), ("count=0", ""))

    def test_a_number_runs_that_many_workers(self):
        for requested, expected in (
            ("2", "count=2"),
            ("4", "count=4"),
            ("08", "count=8"),
        ):
            with self.subTest(requested=requested):
                self.assertEqual(self.count(requested)[0], expected)

    def test_more_than_the_cap_runs_the_cap(self):
        for requested in ("33", "999"):
            with self.subTest(requested=requested):
                count, stdout = self.count(requested)
                self.assertEqual(count, "count=32")
                self.assertIn("::warning title=Pytest workers::", stdout)

    def test_anything_but_a_number_warns_and_runs_one_process(self):
        for requested in ("four", "-n 4", "4 ", "-1", "1234"):
            with self.subTest(requested=requested):
                count, stdout = self.count(requested)
                self.assertEqual(count, "count=0")
                self.assertIn("::warning title=Pytest workers::", stdout)

    def test_the_label_runs_four_whatever_the_variable_says(self):
        for requested in ("", "0", "8", "x"):
            with self.subTest(requested=requested):
                self.assertEqual(self.count(requested, "true"), ("count=4", ""))
        self.assertEqual(self.count("", "false")[0], "count=0")

    def test_the_cap_is_the_conftest_cap(self):
        path = ROOT / "futureagi/tfc/settings/xdist_isolation.py"
        spec = importlib.util.spec_from_file_location("xdist_isolation", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cap = module.MAX_XDIST_WORKERS
        body = script("Pick the pytest workers per shard")
        self.assertIn(f"if (( n > {cap} )); then", body)
        self.assertIn(f"n={cap}\n", body)


class WiringTest(unittest.TestCase):
    def test_the_variable_and_label_reach_the_step_through_env(self):
        picked = step("Pick the pytest workers per shard")
        self.assertIn("REQUESTED: ${{ vars.BACKEND_PYTEST_WORKERS }}\n", picked)
        self.assertIn("LABEL: ${{ steps.label.outputs.xdist }}\n", picked)
        self.assertNotIn("${{", picked.split("        run: |\n", 1)[1])
        self.assertIn("grep -qxF ci:xdist", step("Read the ci:full label"))
        self.assertIn(
            "      pytest_workers: ${{ steps.workers.outputs.count }}\n", WORKFLOW
        )

    def test_main_and_metrics_shards_use_the_count_and_agentic_eval_never(self):
        workers = (
            "WORKERS: ${{ matrix.suite != 'agentic_eval' && "
            "needs.changes.outputs.pytest_workers || '0' }}\n"
        )
        self.assertIn(
            workers, step("Copy the migrated database for each pytest worker")
        )
        shard = step("Run shard")
        self.assertIn(workers, shard)
        # Only the first pass: the retry and the inventory stay one process
        # (test_backend_ci_output.ShardRetryTest runs the step's bash).
        flag = '${xdist:+-n "$xdist" --max-worker-restart=0 --dist worksteal}'
        self.assertEqual(shard.count(flag), 1)
        self.assertIn(
            f"uv run pytest -q -ra --ignore=tests/stress -p collected_ids {flag} \\\n",
            shard,
        )
        self.assertIn("uv run pytest -q -ra -n 0 -p collected_ids \\\n", shard)
        self.assertNotIn(
            "xdist", step("Collect the eligible inventory without sharding")
        )

    def test_each_worker_gets_a_copy_of_the_migrated_database(self):
        copy = step("Copy the migrated database for each pytest worker")
        self.assertIn(
            'createdb -U test_user -T test_tfc_test "test_tfc_test_gw$i"', copy
        )
        # After both ways the migrated database is made, before the shard runs.
        order = [
            m.group(1) for m in re.finditer(r"^      - name: (.+)$", WORKFLOW, re.M)
        ]
        at = order.index("Copy the migrated database for each pytest worker")
        self.assertEqual(
            order[at - 1], "Migrate the test database from zero (no dump for this key)"
        )
        self.assertLess(at, order.index("Run shard"))

    def test_each_worker_gets_a_trajectdb_server_before_any_test_runs(self):
        # TrajectDB keeps spans, traces and scores in one database, so workers
        # that shared a server would read each other's rows. The script starts
        # one server each (test_prepare_trajectdb.py runs it).
        prepare = step("Prepare TrajectDB for the tests")
        self.assertIn(
            "WORKERS: ${{ matrix.suite != 'agentic_eval' && "
            "needs.changes.outputs.pytest_workers || '0' }}\n",
            prepare,
        )
        self.assertIn('run: bash .ci/prepare-trajectdb.sh "$WORKERS"\n', prepare)
        job = WORKFLOW.split("\n  test:\n", 1)[1].split("\n  saml-multiworker:\n", 1)[0]
        self.assertLess(
            job.index("prepare-trajectdb.sh"),
            job.index("uv run pytest .ci/migrated_db"),
        )

    def test_every_job_that_restores_the_dump_applies_the_trajectdb_schema(self):
        # The dump records migration 0078 as applied, so migrate skips it.
        jobs = re.split(r"\n(?=  [a-z][a-z-]*:\n)", WORKFLOW)
        restoring = [job for job in jobs if "db_dump.py restore" in job]
        self.assertEqual(len(restoring), 3)
        for job in restoring:
            with self.subTest(job=job.split(":", 1)[0].strip()):
                self.assertLess(
                    job.index("bash .ci/prepare-trajectdb.sh"),
                    job.index("db_dump.py restore"),
                )


class ExclusiveMarkerTest(unittest.TestCase):
    """The tests that need the machine to themselves run alone.

    collected_ids.ExclusiveTests holds the lock; test_collected_ids.py runs it.
    """

    def test_the_load_sensitive_tests_are_exclusive(self):
        tests = ROOT / "futureagi"
        for file, test in (
            (
                "tracer/tests/test_attachment_sandbox.py",
                "def test_real_sandbox_validates_for_a_busy_non_root_uid(",
            ),
            (
                "tracer/tests/test_attachment_sandbox.py",
                "def test_real_sandbox_still_caps_processes(",
            ),
            (
                "model_hub/tests/skills_hub/test_runtime_files_scale.py",
                "def test_file_usage_counts_batches_before_deduplication(",
            ),
        ):
            with self.subTest(test=test):
                head = (tests / file).read_text(encoding="utf-8").split(test, 1)[0]
                decorators = head.rsplit("\n\n\n", 1)[1]
                self.assertIn("@pytest.mark.exclusive\n", decorators)

    def test_the_marker_is_registered(self):
        ini = (ROOT / "futureagi/pytest.ini").read_text(encoding="utf-8")
        self.assertIn("\n    exclusive: ", ini)


class ScaleSuiteTest(unittest.TestCase):
    """The TrajectDB scale suites run in every full backend run, and cannot skip."""

    JOB = WORKFLOW.split("\n  trajectdb-scale:\n", 1)[1].split("\n  gce:\n", 1)[0]

    def test_the_suites_run_at_ci_size_against_the_pinned_binary(self):
        self.assertIn(
            'bash futureagi/.ci/trajectdb-binary.sh "$RUNNER_TEMP/trajectdb"', self.JOB
        )
        self.assertIn(
            'TRAJECTDB_BIN="$RUNNER_TEMP/trajectdb" '
            "python -m pytest tests/trajectdb_scale\n",
            self.JOB,
        )
        # One more upload would push this run's artifacts past one API page
        # (.github/scripts/test_gce_route.py).
        self.assertNotIn("upload-artifact", self.JOB)
        self.assertIn("      TRAJECTDB_SCALE_PROFILE: ci\n", self.JOB)
        self.assertIn('      TRAJECTDB_SCALE_JOBS: "3"\n', self.JOB)

    def test_a_missing_binary_fails_instead_of_skipping(self):
        self.assertIn('      TRAJECTDB_SCALE_REQUIRED: "1"\n', self.JOB)
        suite = (ROOT / "tests/trajectdb_scale/test_scale_ci.py").read_text()
        self.assertIn('os.environ.get("TRAJECTDB_SCALE_REQUIRED") == "1"', suite)
        self.assertNotIn("continue-on-error", self.JOB)

    def test_the_required_check_waits_for_it(self):
        gate = WORKFLOW.split("\n  backend-tests:\n", 1)[1]
        self.assertIn("        trajectdb-scale,\n", gate.split("    if:", 1)[0])
        self.assertIn('.["trajectdb-scale"]', gate)


if __name__ == "__main__":
    unittest.main()
