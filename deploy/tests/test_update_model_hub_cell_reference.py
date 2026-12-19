"""Tests for the model_hub_cell large-volume reference fixture."""

from __future__ import annotations

import ast
import collections
import contextlib
import io
import runpy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_model_hub_cell_reference as reference
from scripts import update_rehearsal_shipping as shipping

CONTEXT = {
    "namespace": "synthetic-cell-unit",
    "organization_id": "1" * 32,
    "workspace_id": "2" * 32,
}


def rows_program(program=reference.ROWS):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rows.py"
        path.write_text(program, encoding="utf-8")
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
        counts = collections.Counter(
            reference.cell_cohort(ordinal) for ordinal in range(start, stop)
        )
        if self.corrupt and start == 0:
            counts["pass"] -= 1
        return {"cohorts": {name: count for name, count in counts.items() if count}}


class ModelHubCellReferenceTests(unittest.TestCase):
    def test_payloads_produce_deterministic_valid_cells_and_parents(self):
        program = rows_program()
        roots = program["roots"]()
        self.assertEqual(len(roots["Dataset"]), 1)
        self.assertEqual(len(roots["Column"]), reference.COLUMNS_PER_DATASET)
        dataset = roots["Dataset"][0]
        columns = {c["id"]: c for c in roots["Column"]}
        self.assertEqual(
            set(dataset) - {"organization_id", "workspace_id", "user_id"}
            | {"organization", "workspace", "user"},
            set(reference.DATASET_FIELDS),
        )
        for col in roots["Column"]:
            self.assertEqual(
                set(col) - {"dataset_id"} | {"dataset"},
                set(reference.COLUMN_FIELDS),
            )
            self.assertEqual(col["dataset_id"], dataset["id"])

        chunk = program["payloads"](0, reference.CHUNK_ROWS)
        expected_rows = reference.CHUNK_ROWS // reference.COLUMNS_PER_DATASET
        self.assertEqual(len(chunk["Row"]), expected_rows)
        self.assertEqual(len(chunk["Cell"]), reference.CHUNK_ROWS)
        row_ids = {r["id"] for r in chunk["Row"]}
        for cell in chunk["Cell"]:
            self.assertIn(cell["row_id"], row_ids)
            self.assertIn(cell["column_id"], columns)
            self.assertEqual(cell["dataset_id"], dataset["id"])
            self.assertEqual(
                set(cell) - {"dataset_id", "column_id", "row_id"}
                | {"dataset", "column", "row"},
                set(reference.CELL_FIELDS),
            )
        # Re-evaluating is completely deterministic.
        self.assertEqual(
            program["payloads"](0, 40),
            program["payloads"](0, 40),
        )

    def test_plan_counts_cycles_and_tails(self):
        for total in (100000, 100007, 100063):
            expected = collections.Counter(
                reference.cell_cohort(ordinal) for ordinal in range(total)
            )
            for name in reference.COHORTS:
                expected.setdefault(name, 0)
            self.assertEqual(
                reference.model_hub_cell_reference_plan(total), dict(expected)
            )

    def test_container_programs_compile_cleanly(self):
        for program in (reference.PREPARE, reference.CHUNK, reference.VERIFY):
            compile(
                shipping.DJANGO_PREFIX + program,
                "<model-hub-cell-product-operation>",
                "exec",
            )
        self.assertIn("mapped == columns", reference.PREPARE)
        self.assertIn("SET TRANSACTION READ ONLY", reference.VERIFY)

    def seed(self, driver, rows=100000):
        reference.seed_model_hub_cell_reference(
            driver, rows, prefix="", producer=rehearsal
        )

    def test_registered_scale_prepares_seeds_verifies_and_rechecks_idempotently(self):
        driver = ReferenceTransport()
        self.seed(driver, 100010)
        self.assertEqual(
            [program for program, _ in driver.calls],
            [reference.PREPARE] + [reference.CHUNK] * 41 + [reference.VERIFY] * 41,
        )
        self.assertEqual(
            driver.corpus["reference_seed_operations"][0]["cohorts"],
            reference.model_hub_cell_reference_plan(100010),
        )
        # Second seed call at the same scale only re-verifies.
        driver.calls.clear()
        self.seed(driver, 100010)
        self.assertEqual(
            [program for program, _ in driver.calls], [reference.VERIFY] * 41
        )

    def test_interrupted_seed_and_corrupt_verification_refuse_and_recover(self):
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
            driver.corpus["reference_seed_operations"][0]["counts"],
            {"model_hub_cell": 100000},
        )

    def test_invalid_scale_or_dispatch_mismatch_raises_manual_release(self):
        driver = ReferenceTransport()
        for bad_rows in (True, 99999, 100000001):
            with (
                self.subTest(rows=bad_rows),
                self.assertRaisesRegex(
                    rehearsal.ManualRelease, "high_volume_reference_unavailable"
                ),
            ):
                self.seed(driver, bad_rows)
        del driver.witnesses.namespaces["source"]["headers"]["X-Workspace-Id"]
        with self.assertRaisesRegex(
            rehearsal.ManualRelease, "high_volume_reference_unavailable"
        ):
            self.seed(driver)
        self.assertEqual(driver.calls, [])

        # ShippingRehearsal refuses clickhouse or mismatched table/model entries.
        ship_driver = object.__new__(shipping.ShippingRehearsal)
        entry = {
            "database": "postgres",
            "app_label": "model_hub",
            "model": "Cell",
            "table": "model_hub_cell",
        }
        for bad_entry in (
            {**entry, "database": "clickhouse"},
            {**entry, "table": "model_hub_row"},
            {**entry, "model": "Row"},
        ):
            with (
                self.subTest(entry=bad_entry),
                self.assertRaisesRegex(
                    rehearsal.ManualRelease, "high_volume_reference_unavailable"
                ),
            ):
                ship_driver.seed_reference_table(bad_entry, 100000)

    def test_source_fields_are_in_every_seedable_release_and_dev(self):
        # model_hub seeds a reviewed subset of each model's fields, so a release
        # (or dev) may add fields; it may never drop or rename one we write.
        from deploy.tests.reference_inventory_sources import (
            read_source,
            source_revisions,
        )

        base_fields = {"created_at", "updated_at", "deleted", "deleted_at"}
        expected = {
            "Dataset": set(reference.DATASET_FIELDS) - base_fields,
            "Column": set(reference.COLUMN_FIELDS) - base_fields,
            "Row": set(reference.ROW_FIELDS) - base_fields,
            "Cell": set(reference.CELL_FIELDS) - base_fields,
        }
        for revision in [*source_revisions(), None]:
            raw = read_source(revision, "futureagi/model_hub/models/develop_dataset.py")
            tree = ast.parse(raw)
            found = {}
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name in expected:
                    cols = set()
                    for stmt in node.body:
                        if (
                            isinstance(stmt, ast.Assign)
                            and len(stmt.targets) == 1
                            and isinstance(stmt.targets[0], ast.Name)
                        ):
                            cols.add(stmt.targets[0].id)
                    found[node.name] = cols
            with self.subTest(revision=revision or "dev"):
                self.assertEqual(set(found), set(expected))
                for model_name, expected_cols in expected.items():
                    self.assertLessEqual(expected_cols, found[model_name])

    def test_every_source_field_list_is_in_each_seedable_release_and_dev(self):
        # Every model_hub reference program checks SOURCE_FIELDS <= the model's
        # fields, so each list must hold at every release the seed runs on.
        from deploy.tests.reference_inventory_sources import (
            field_names,
            source_revisions,
        )
        from scripts import update_rehearsal_model_hub_reference as model_hub

        for revision in [*source_revisions(), None]:
            for name, fields in model_hub._MODEL_HUB_SOURCE_FIELDS.items():
                with self.subTest(revision=revision or "dev", model=name):
                    actual = set(field_names(revision, "model_hub", name))
                    self.assertFalse(fields - actual, sorted(fields - actual))

    def test_prepare_rows_program_executes_silently(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ns = rows_program()
        self.assertEqual(output.getvalue(), "")
        self.assertIn("payloads", ns)


if __name__ == "__main__":
    unittest.main()
