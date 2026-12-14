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
        for requested in ("15", "999"):
            with self.subTest(requested=requested):
                count, stdout = self.count(requested)
                self.assertEqual(count, "count=14")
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


class ExclusiveMarkerTest(unittest.TestCase):
    """The tests that failed on load under four workers run alone.

    collected_ids.ExclusiveTests holds the lock; test_collected_ids.py runs it.
    """

    def test_the_load_sensitive_tests_are_exclusive(self):
        tests = ROOT / "futureagi/tracer/tests"
        for file, test in (
            (
                "test_bounded_filter_key_ch25.py",
                "def test_eval_candidate_reader_proves_large_prefix_on_ch25(",
            ),
            (
                "test_users_matching_walk_ch25.py",
                "def test_published_totals_are_whole_window_not_slice(",
            ),
        ):
            with self.subTest(test=test):
                head = (tests / file).read_text(encoding="utf-8").split(test, 1)[0]
                decorators = head.rsplit("\n\n\n", 1)[1]
                self.assertIn("@pytest.mark.exclusive\n", decorators)

    def test_the_marker_is_registered(self):
        ini = (ROOT / "futureagi/pytest.ini").read_text(encoding="utf-8")
        self.assertIn("\n    exclusive: ", ini)


class WorkerScopedQueryLogTest(unittest.TestCase):
    """system.query_log is shared by every xdist worker's database.

    These reads failed under four workers on other workers' statements.
    """

    def test_the_forward_history_reads_are_this_database_s_only(self):
        path = (
            "futureagi/tracer/tests/test_derived_metric_forward_history_clickhouse.py"
        )
        source = (ROOT / path).read_text(encoding="utf-8")
        reads = source.split("system.query_log ")[1:]
        self.assertEqual(len(reads), 4)
        for read in reads:
            statement = read.split(",\n", 1)[0]
            self.assertIn("current_database = currentDatabase()", statement)


if __name__ == "__main__":
    unittest.main()
