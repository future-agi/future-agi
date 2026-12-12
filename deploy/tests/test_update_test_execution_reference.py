import collections
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_shipping as shipping
from scripts import update_rehearsal_test_execution_reference as reference

CONTEXT = {
    "namespace": "synthetic-execution-unit",
    "organization_id": "1" * 32,
    "workspace_id": "2" * 32,
}


def rows_program():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rows.py"
        path.write_text(reference.ROWS)
        return runpy.run_path(str(path), init_globals={"a": CONTEXT})


class ReferenceTransport:
    def __init__(self):
        self.calls = []
        self.corpus = {}
        self.witnesses = SimpleNamespace(
            namespaces={
                "source": {
                    "namespace": CONTEXT["namespace"],
                    "headers": {
                        "X-Organization-Id": CONTEXT["organization_id"],
                        "X-Workspace-Id": CONTEXT["workspace_id"],
                        "Authorization": "synthetic-do-not-forward",
                    },
                }
            }
        )
        self.prepared = False
        self.committed = set()
        self.interrupt = None
        self.corrupt = False

    def app_python(self, program, arguments):
        self.calls.append((program, arguments))
        if program == reference.PREPARE:
            self.prepared = True
            return {"ready": True}
        assert self.prepared
        start, stop = arguments["start"], arguments["stop"]
        if program == reference.CHUNK:
            if start == self.interrupt:
                raise RuntimeError("synthetic interrupted transaction")
            skipped = start in self.committed
            self.committed.add(start)
            return {"skipped": skipped}
        assert program == reference.VERIFY and start in self.committed
        statuses = collections.Counter(
            reference.execution_status(ordinal) for ordinal in range(start, stop)
        )
        if self.corrupt and start == 0:
            statuses["failed"] -= 1
        result = {"cohorts": {name: count for name, count in statuses.items() if count}}
        if start % reference.BLOCK_ROWS == 0:
            end = min(start + reference.BLOCK_ROWS, arguments["rows"])
            run_index = rows_program()["run_index"]
            counts = collections.Counter(run_index(i) for i in range(start, end))
            result["block"] = {
                "executions": end - start,
                "runs": len(counts),
                "busiest": max(counts.values()),
                "quietest": min(counts.values()),
            }
        return result


class TestExecutionReferenceTests(unittest.TestCase):
    def test_block_spreads_skewed_runs_over_months_with_exact_cohorts(self):
        program = rows_program()
        executions, runs, links = [], [], []
        for start in range(0, reference.BLOCK_ROWS, reference.CHUNK_ROWS):
            rows, chunk_links = program["payloads"](start, start + reference.CHUNK_ROWS)
            self.assertEqual(bool(rows["Run"]), start == 0)
            executions += rows["Test"]
            runs += rows["Run"]
            links += chunk_links
        self.assertEqual(len(runs), reference.RUNS_PER_BLOCK)
        per_run = collections.Counter(row["run_test_id"] for row in executions)
        self.assertEqual(set(per_run), {row["id"] for row in runs})
        self.assertEqual((max(per_run.values()), min(per_run.values())), (3163, 50))
        months = {row["created_at"].strftime("%Y-%m") for row in executions}
        self.assertEqual(len(months), 18)
        self.assertEqual(
            len({row["created_at"] for row in executions}), reference.BLOCK_ROWS
        )
        self.assertEqual(
            collections.Counter(row["status"] for row in executions),
            reference.test_execution_reference_plan(reference.BLOCK_ROWS),
        )
        run_created = {row["id"]: row["created_at"] for row in runs}
        run_scenarios = collections.defaultdict(list)
        for run, scenario in links:
            run_scenarios[run].append(str(scenario))
        for row in executions:
            self.assertLess(run_created[row["run_test_id"]], row["created_at"])
            self.assertLess(row["created_at"], row["started_at"])
            self.assertLess(row["started_at"], row["completed_at"])
            self.assertEqual(row["scenario_ids"], run_scenarios[row["run_test_id"]])
            self.assertEqual(row["total_calls"], row["total_scenarios"] * row["trials"])
            self.assertLessEqual(
                row["completed_calls"] + row["failed_calls"], row["total_calls"]
            )
            self.assertEqual(row["error_reason"] is not None, row["status"] == "failed")
            self.assertEqual(
                row["eval_explanation_summary_status"] == "completed",
                row["status"] == "completed",
            )
            self.assertLessEqual(
                set(row) - {"run_test_id"} | {"run_test"},
                set(reference.TEST_EXECUTION_FIELDS),
            )
        self.assertEqual(len({row["total_calls"] for row in executions}), 8)
        self.assertEqual(program["payloads"](0, 10), program["payloads"](0, 10))
        tail, tail_links = program["payloads"](100000, 100002)
        self.assertEqual(len(tail["Run"]), reference.RUNS_PER_BLOCK)
        self.assertFalse({row["id"] for row in tail["Run"]} & set(run_created))
        self.assertTrue(set(run_created).isdisjoint(run for run, _ in tail_links))

    def test_plan_counts_partial_cycles(self):
        self.assertEqual(
            reference.test_execution_reference_plan(100013),
            {"completed": 85010, "failed": 10002, "cancelled": 5001},
        )

    def test_container_programs_compile_against_source_inventory(self):
        for program in (reference.PREPARE, reference.CHUNK, reference.VERIFY):
            compile(
                shipping.DJANGO_PREFIX + program,
                "<test-execution-product-operation>",
                "exec",
            )
        self.assertIn("mapped==columns", reference.PREPARE)
        self.assertIn("SET TRANSACTION READ ONLY", reference.VERIFY)
        self.assertNotIn("idx_testexec_runtest_created", reference.PREPARE)

    def seed(self, driver, rows=100000):
        reference.seed_test_execution_reference(
            driver, rows, prefix="", producer=rehearsal
        )

    def test_registered_scale_prepares_then_seeds_and_verifies_in_bounds(self):
        driver = ReferenceTransport()
        self.seed(driver, 100002)
        self.assertEqual(
            [program for program, _ in driver.calls],
            [reference.PREPARE] + [reference.CHUNK] * 41 + [reference.VERIFY] * 41,
        )
        self.assertEqual(driver.calls[0][1], dict(CONTEXT, rows=100002))
        self.assertEqual(
            driver.calls[-1][1], dict(CONTEXT, rows=100002, start=100000, stop=100002)
        )
        (operation,) = driver.corpus["reference_seed_operations"]
        self.assertEqual(operation["counts"], {"simulate_test_execution": 100002})
        self.assertEqual(
            operation["cohorts"],
            {"completed": 85002, "failed": 10000, "cancelled": 5000},
        )
        self.assertEqual(
            [block["executions"] for block in operation["run_blocks"]], [100000, 2]
        )
        self.assertEqual(
            operation["run_blocks"][-1],
            {"executions": 2, "runs": 2, "busiest": 1, "quietest": 1},
        )
        driver.calls.clear()
        self.seed(driver, 100002)
        self.assertEqual(
            [program for program, _ in driver.calls], [reference.VERIFY] * 41
        )
        self.assertEqual(len(driver.corpus["reference_seed_operations"]), 1)

    def test_run_summary_must_match_the_requested_block_length(self):
        driver = ReferenceTransport()
        observe = driver.app_python

        def measure(program, arguments):
            result = observe(program, arguments)
            if "block" in result and arguments["start"] == reference.BLOCK_ROWS:
                result["block"].update(runs=2, quietest=1, busiest=2)
            return result

        with (
            mock.patch.object(driver, "app_python", side_effect=measure),
            self.assertRaisesRegex(
                rehearsal.ManualRelease, "high_volume_reference_unavailable"
            ),
        ):
            self.seed(driver, 100003)
        self.assertFalse(driver.corpus)

    def test_interrupted_seed_replays_committed_chunks_and_refuses_bad_verification(
        self,
    ):
        driver = ReferenceTransport()
        driver.interrupt = 2500
        with self.assertRaisesRegex(RuntimeError, "interrupted transaction"):
            self.seed(driver)
        self.assertEqual(driver.committed, {0})
        self.assertFalse(driver.corpus)
        driver.interrupt = None
        driver.corrupt = True
        with self.assertRaisesRegex(
            rehearsal.ManualRelease, "high_volume_reference_unavailable"
        ):
            self.seed(driver)
        self.assertFalse(driver.corpus)
        driver.corrupt = False
        self.seed(driver)
        self.assertEqual(len(driver.committed), 40)
        self.assertEqual(
            driver.corpus["reference_seed_operations"][0]["cohorts"],
            {"completed": 85000, "failed": 10000, "cancelled": 5000},
        )

    def test_invalid_scale_or_context_leaves_database_untouched(self):
        driver = ReferenceTransport()
        for rows in (True, 99999, 100000001):
            with (
                self.subTest(rows=rows),
                self.assertRaisesRegex(
                    rehearsal.ManualRelease, "high_volume_reference_unavailable"
                ),
            ):
                self.seed(driver, rows)
        del driver.witnesses.namespaces["source"]["headers"]["X-Workspace-Id"]
        with self.assertRaisesRegex(
            rehearsal.ManualRelease, "high_volume_reference_unavailable"
        ):
            self.seed(driver)
        self.assertEqual(driver.calls, [])
