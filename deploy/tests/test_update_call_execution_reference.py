import collections
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_call_execution_reference as reference
from scripts import update_rehearsal_shipping as shipping


CONTEXT = {
    "namespace": "synthetic-call-execution-unit",
    "organization_id": "1" * 32,
    "workspace_id": "2" * 32,
}


def rows_program():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rows.py"
        path.write_text(reference.ROWS)
        return runpy.run_path(str(path), init_globals={"a": CONTEXT})


class ReferenceTransport:
    def __init__(self, *, has_surface_status=False):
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
        self.has_surface_status = has_surface_status
        self.prepared = False
        self.committed = set()
        self.interrupt = None
        self.corrupt = False

    def app_python(self, program, arguments):
        self.calls.append((program, arguments))
        if program == reference.PREPARE:
            self.prepared = True
            return {"ready": True, "has_surface_status": self.has_surface_status}
        assert self.prepared
        start, stop = arguments["start"], arguments["stop"]
        if program == reference.CHUNK:
            if start == self.interrupt:
                raise RuntimeError("synthetic interrupted transaction")
            skipped = start in self.committed
            self.committed.add(start)
            return {"skipped": skipped}
        assert program == reference.VERIFY and start in self.committed
        cohorts = collections.Counter(
            reference.call_status(ordinal) for ordinal in range(start, stop)
        )
        if self.corrupt and start == 0:
            cohorts["failed"] -= 1
        result = {"cohorts": {name: count for name, count in cohorts.items() if count}}
        if self.has_surface_status:
            sc = collections.Counter(
                reference.surface_status(ordinal) or "no_surface_status"
                for ordinal in range(start, stop)
            )
            result["surface_cohorts"] = dict(sc)
        return result


class CallExecutionReferenceTests(unittest.TestCase):
    def test_payloads_have_linked_parents_and_exact_cohorts_with_and_without_surface_status(
        self,
    ):
        program = rows_program()
        for include_surface in (False, True):
            with self.subTest(include_surface=include_surface):
                rows = program["payloads"](
                    0, reference.CHUNK_ROWS, include_surface_status=include_surface
                )
                self.assertEqual(len(rows["Test"]), 25)
                self.assertEqual(len(rows["Call"]), 2500)
                tests = {row["id"]: row for row in rows["Test"]}
                cohort_counts = collections.Counter()
                surface_counts = collections.Counter()
                for call in rows["Call"]:
                    execution = tests[call["test_execution_id"]]
                    self.assertEqual(execution["status"], "completed")
                    self.assertEqual(
                        call["call_metadata"].get("eval_completed"), True
                    )
                    fields = set(call)
                    for fk in ("test_execution_id", "scenario_id"):
                        self.assertIn(fk, fields)
                    normalized = (
                        fields - {"test_execution_id", "scenario_id"}
                    ) | {"test_execution", "scenario"}
                    if include_surface:
                        self.assertIn("surface_measurement_status", call)
                        self.assertLessEqual(
                            normalized,
                            set(reference.CALL_EXECUTION_BASE_FIELDS)
                            | {"surface_measurement_status"},
                        )
                        surface_counts[
                            call["surface_measurement_status"] or "no_surface_status"
                        ] += 1
                    else:
                        self.assertNotIn("surface_measurement_status", call)
                        self.assertLessEqual(
                            normalized, set(reference.CALL_EXECUTION_BASE_FIELDS)
                        )
                    cohort_counts[call["status"]] += 1
                self.assertEqual(
                    cohort_counts, reference.call_execution_reference_plan(2500)
                )
                if include_surface:
                    self.assertEqual(
                        surface_counts, reference.call_execution_surface_plan(2500)
                    )
                self.assertEqual(
                    rows,
                    program["payloads"](
                        0, reference.CHUNK_ROWS, include_surface_status=include_surface
                    ),
                )
        tail = program["payloads"](100000, 100002, include_surface_status=True)
        self.assertEqual(tail["Test"][0]["trials"], 2)
        self.assertEqual(tail["Test"][0]["total_calls"], 2)
        self.assertEqual(
            tail["Call"][0]["surface_measurement_status"], "measured"
        )

    def test_plan_counts_partial_cycles(self):
        self.assertEqual(
            reference.call_execution_reference_plan(100013),
            {"completed": 85010, "failed": 10002, "cancelled": 5001},
        )
        surface = reference.call_execution_surface_plan(100013)
        self.assertEqual(sum(surface.values()), 100013)
        self.assertGreater(surface["bot_challenge"], 0)
        self.assertGreater(surface["provider_error"], 0)
        self.assertGreater(surface["agent_induced_block"], 0)

    def test_container_programs_compile_against_source_inventory(self):
        for program in (reference.PREPARE, reference.CHUNK, reference.VERIFY):
            compile(
                shipping.DJANGO_PREFIX + program,
                "<call-execution-product-operation>",
                "exec",
            )
        self.assertIn("mapped == columns", reference.PREPARE)
        self.assertIn("SET TRANSACTION READ ONLY", reference.VERIFY)
        self.assertNotIn("Authorization", reference.PREPARE)

    def seed(self, driver, rows=100000):
        reference.seed_call_execution_reference(
            driver, rows, prefix="", producer=rehearsal
        )

    def test_registered_scale_prepares_then_seeds_and_verifies_in_bounds(self):
        for has_surface in (False, True):
            with self.subTest(has_surface=has_surface):
                driver = ReferenceTransport(has_surface_status=has_surface)
                self.seed(driver, 100002)
                self.assertEqual(
                    [program for program, _ in driver.calls],
                    [reference.PREPARE]
                    + [reference.CHUNK] * 41
                    + [reference.VERIFY] * 41,
                )
                self.assertEqual(driver.calls[0][1], dict(CONTEXT, rows=100002))
                self.assertEqual(
                    driver.calls[-1][1],
                    dict(CONTEXT, rows=100002, start=100000, stop=100002),
                )
                (operation,) = driver.corpus["reference_seed_operations"]
                self.assertEqual(
                    operation["counts"], {"simulate_call_execution": 100002}
                )
                self.assertEqual(
                    operation["cohorts"],
                    {"completed": 85002, "failed": 10000, "cancelled": 5000},
                )
                if has_surface:
                    self.assertEqual(
                        operation["surface_cohorts"],
                        reference.call_execution_surface_plan(100002),
                    )
                else:
                    self.assertNotIn("surface_cohorts", operation)
                driver.calls.clear()
                self.seed(driver, 100002)
                self.assertEqual(
                    [program for program, _ in driver.calls],
                    [reference.VERIFY] * 41,
                )
                self.assertEqual(
                    len(driver.corpus["reference_seed_operations"]), 1
                )

    def test_interrupted_seed_replays_committed_chunks_and_refuses_bad_verification(
        self,
    ):
        driver = ReferenceTransport(has_surface_status=False)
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
