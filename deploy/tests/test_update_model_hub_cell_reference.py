"""Tests for the model_hub_cell large-volume reference fixture."""

from __future__ import annotations

import ast
import collections
import contextlib
import copy
import io
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_model_hub_reference as reference
from scripts import update_rehearsal_shipping as shipping

CONTEXT = {
    "namespace": "synthetic-cell-unit",
    "organization_id": "1" * 32,
    "workspace_id": "2" * 32,
}


def rows_program(program=reference.MODEL_HUB_REFERENCE_ROWS):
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
        self.prepared = set()
        self.committed = {"row": set(), "cell": set()}
        self.interrupt = None
        self.corrupt = False

    def app_python(self, program, arguments):
        self.calls.append((program, dict(arguments)))
        row_prepare = shipping.DJANGO_PREFIX + reference.MODEL_HUB_ROW_REFERENCE_PREPARE
        row_chunk = shipping.DJANGO_PREFIX + reference.MODEL_HUB_ROW_REFERENCE_CHUNK
        row_verify = shipping.DJANGO_PREFIX + reference.MODEL_HUB_ROW_REFERENCE_VERIFY
        cell_prepare = (
            shipping.DJANGO_PREFIX + reference.MODEL_HUB_CELL_REFERENCE_PREPARE
        )
        cell_chunk = shipping.DJANGO_PREFIX + reference.MODEL_HUB_CELL_REFERENCE_CHUNK
        cell_verify = shipping.DJANGO_PREFIX + reference.MODEL_HUB_CELL_REFERENCE_VERIFY

        if program == row_prepare:
            self.prepared.add("row")
            return {"ready": True}
        if program == cell_prepare:
            assert "row" in self.prepared
            self.prepared.add("cell")
            return {"ready": True}
        start, stop = arguments["start"], arguments["stop"]
        if program == row_chunk:
            assert "row" in self.prepared
            skipped = start in self.committed["row"]
            self.committed["row"].add(start)
            return {"skipped": skipped}
        if program == row_verify:
            assert start in self.committed["row"]
            hi = reference.model_hub_row_reference_plan(stop)
            lo = reference.model_hub_row_reference_plan(start)
            return {
                "cohorts": {
                    k: hi[k] - lo.get(k, 0) for k in hi if hi[k] - lo.get(k, 0) > 0
                }
            }
        if program == cell_chunk:
            assert "cell" in self.prepared
            if start == self.interrupt:
                raise RuntimeError("synthetic interrupted transaction")
            skipped = start in self.committed["cell"]
            self.committed["cell"].add(start)
            return {"skipped": skipped}
        assert program == cell_verify and start in self.committed["cell"]
        counts = collections.Counter(
            reference.model_hub_cell_cohort(ordinal) for ordinal in range(start, stop)
        )
        if self.corrupt and start == 0:
            counts["pass"] -= 1
        return {"cohorts": {name: count for name, count in counts.items() if count}}


class ModelHubCellReferenceTests(unittest.TestCase):
    def _driver(self):
        transport = ReferenceTransport()
        driver = object.__new__(shipping.ShippingRehearsal)
        driver.corpus = transport.corpus
        driver.witnesses = transport.witnesses
        driver.app_python = transport.app_python
        return driver, transport

    def test_payloads_produce_deterministic_valid_cells_and_parents(self):
        program = rows_program()
        dataset = program["root_dataset"]()["Dataset"][0]
        columns_list = program["root_columns"]()["Column"]
        self.assertEqual(
            len(columns_list), reference.MODEL_HUB_CELL_COLUMNS_PER_DATASET
        )
        columns = {c["id"]: c for c in columns_list}
        for col in columns_list:
            self.assertEqual(
                set(col) - {"dataset_id"} | {"dataset"},
                set(reference._MODEL_HUB_SOURCE_FIELDS["Column"]),
            )
            self.assertEqual(col["dataset_id"], dataset["id"])

        row_chunk = program["row_payloads"](0, reference.MODEL_HUB_REFERENCE_CHUNK_ROWS)
        row_ids = {r["id"] for r in row_chunk["Row"]}
        cell_chunk = program["cell_payloads"](
            0, reference.MODEL_HUB_REFERENCE_CHUNK_ROWS
        )
        self.assertEqual(
            len(cell_chunk["Cell"]), reference.MODEL_HUB_REFERENCE_CHUNK_ROWS
        )
        for cell in cell_chunk["Cell"]:
            self.assertIn(cell["row_id"], row_ids)
            self.assertIn(cell["column_id"], columns)
            self.assertEqual(cell["dataset_id"], dataset["id"])
            self.assertEqual(
                set(cell) - {"dataset_id", "column_id", "row_id"}
                | {"dataset", "column", "row"},
                set(reference._MODEL_HUB_SOURCE_FIELDS["Cell"]),
            )
        # Re-evaluating is completely deterministic.
        self.assertEqual(
            program["cell_payloads"](0, 40),
            program["cell_payloads"](0, 40),
        )

    def test_plan_counts_cycles_and_tails(self):
        for total in (100000, 100007, 100063):
            expected = collections.Counter(
                reference.model_hub_cell_cohort(ordinal) for ordinal in range(total)
            )
            self.assertEqual(
                reference.model_hub_cell_reference_plan(total),
                {k: v for k, v in expected.items() if v},
            )

    def test_container_programs_compile_cleanly_and_verify_is_read_only(self):
        for program in (
            reference.MODEL_HUB_CELL_REFERENCE_PREPARE,
            reference.MODEL_HUB_CELL_REFERENCE_CHUNK,
            reference.MODEL_HUB_CELL_REFERENCE_VERIFY,
        ):
            compile(
                shipping.DJANGO_PREFIX + program,
                "<model-hub-cell-product-operation>",
                "exec",
            )
        self.assertIn(
            "SET TRANSACTION READ ONLY", reference.MODEL_HUB_CELL_REFERENCE_VERIFY
        )
        verify_tail = reference.MODEL_HUB_CELL_REFERENCE_VERIFY[
            len(reference._MODEL_HUB_REFERENCE_COMMON) :
        ]
        self.assertIn("with transaction.atomic():\n    read_only()", verify_tail)
        for token in (
            "write_chunk(",
            "bulk_create",
            "bulk_update",
            ".save(",
            ".create(",
            ".update(",
            ".delete(",
        ):
            self.assertNotIn(token, verify_tail)

    def test_registered_scale_prepares_seeds_verifies_and_rechecks_idempotently(self):
        driver, transport = self._driver()
        entry = next(
            r
            for r in rehearsal.load_high_volume_registry()
            if r["database"] == "postgres" and r.get("table") == "model_hub_cell"
        )
        driver.seed_reference_table(copy.deepcopy(entry), 100010)
        ops = driver.corpus["reference_seed_operations"]
        self.assertEqual(
            [op["table"] for op in ops], ["model_hub_row", "model_hub_cell"]
        )
        self.assertEqual(ops[1]["chunks"], 41)
        self.assertEqual(
            ops[1]["cohorts"],
            reference.model_hub_cell_reference_plan(100010),
        )
        # Second seed call at the same scale only re-verifies.
        transport.calls.clear()
        driver.seed_model_hub_cell_reference(100010)
        self.assertEqual(len(transport.calls), 41)
        self.assertTrue(
            all(
                prog
                == shipping.DJANGO_PREFIX + reference.MODEL_HUB_CELL_REFERENCE_VERIFY
                for prog, _ in transport.calls
            )
        )
        self.assertEqual(
            driver.verify_model_hub_cell_reference(),
            reference.model_hub_cell_reference_plan(100010),
        )

    def test_interrupted_seed_and_corrupt_verification_refuse_and_recover(self):
        driver, transport = self._driver()
        driver.seed_model_hub_row_reference(100000)
        transport.interrupt = 2500
        with self.assertRaisesRegex(RuntimeError, "interrupted transaction"):
            driver.seed_model_hub_cell_reference(100000)
        self.assertEqual(transport.committed["cell"], {0})
        self.assertEqual(
            [op["table"] for op in driver.corpus["reference_seed_operations"]],
            ["model_hub_row"],
        )
        transport.interrupt = None
        transport.corrupt = True
        with self.assertRaisesRegex(
            rehearsal.ManualRelease, "high_volume_reference_unavailable"
        ):
            driver.seed_model_hub_cell_reference(100000)
        transport.corrupt = False
        driver.seed_model_hub_cell_reference(100000)
        self.assertEqual(len(transport.committed["cell"]), 40)
        self.assertEqual(
            driver.corpus["reference_seed_operations"][-1]["counts"],
            {"model_hub_cell": 100000},
        )

    def test_cell_dispatch_requires_parent_row_and_never_writes_measured_tables(self):
        registry = rehearsal.load_high_volume_registry()
        entries = tuple(
            next(
                r
                for r in registry
                if r["database"] == "postgres" and r.get("table") == t
            )
            for t in (
                "model_hub_cell",
                "model_hub_score",
                "model_hub_queueitem",
                "model_hub_row",
            )
        )
        # Registry orders Cell before Row; pre-seeding Row keeps Row unmutated once measured.
        writes = {
            "seed_model_hub_row_reference": {"model_hub_row"},
            "seed_model_hub_cell_reference": {"model_hub_cell"},
            "seed_model_hub_queueitem_reference": {"model_hub_queueitem"},
            "seed_model_hub_score_reference": {"model_hub_score"},
        }
        driver = object.__new__(shipping.ShippingRehearsal)
        measured, seeded = [], set()

        def make_seed(name):
            def seed(rows):
                if name in seeded:
                    return
                seeded.add(name)
                touched = writes[name] & set(measured)
                if touched:
                    raise AssertionError(
                        name + " wrote measured " + ",".join(sorted(touched))
                    )

            return seed

        for name in writes:
            setattr(driver, name, make_seed(name))

        def measure(entry):
            measured.append(entry["table"])
            return dict(
                engine="postgres",
                table="public." + entry["table"],
                rows=100000,
                bytes=1,
            )

        rehearsal.seed_reference_tables(entries, driver.seed_reference_table, measure)
        self.assertEqual(measured, [r["table"] for r in entries])

    def test_invalid_scale_or_dispatch_mismatch_raises_manual_release(self):
        driver, transport = self._driver()
        for bad_rows in (True, 99999, 100000001):
            with (
                self.subTest(rows=bad_rows),
                self.assertRaisesRegex(
                    rehearsal.ManualRelease, "high_volume_reference_unavailable"
                ),
            ):
                driver.seed_model_hub_cell_reference(bad_rows)
        # Missing parent Row raises ManualRelease before any container call.
        with self.assertRaisesRegex(
            rehearsal.ManualRelease, "high_volume_reference_unavailable"
        ):
            driver.seed_model_hub_cell_reference(100000)
        self.assertEqual(transport.calls, [])

        # ShippingRehearsal refuses clickhouse or mismatched table/model entries.
        ship_driver = object.__new__(shipping.ShippingRehearsal)
        ship_driver.seed_model_hub_row_reference = mock.Mock()
        ship_driver.seed_model_hub_cell_reference = mock.Mock()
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

    def test_source_fields_match_supported_release_models(self):
        from deploy.tests.test_update_usage_reference import REVISIONS, ROOT

        base_fields = {"created_at", "updated_at", "deleted", "deleted_at"}
        expected = {
            "Dataset": set(reference._MODEL_HUB_SOURCE_FIELDS["Dataset"]) - base_fields,
            "Column": set(reference._MODEL_HUB_SOURCE_FIELDS["Column"]) - base_fields,
            "Row": set(reference._MODEL_HUB_SOURCE_FIELDS["Row"]) - base_fields,
            "Cell": set(reference._MODEL_HUB_SOURCE_FIELDS["Cell"]) - base_fields,
        }
        for revision in REVISIONS + ("HEAD",):
            raw = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(ROOT),
                    "show",
                    f"{revision}:futureagi/model_hub/models/develop_dataset.py",
                ],
                text=True,
            )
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
            with self.subTest(revision=revision):
                if revision == "HEAD":
                    for model_name, expected_fields in expected.items():
                        self.assertLessEqual(
                            expected_fields, found.get(model_name, set())
                        )
                else:
                    self.assertEqual(found, expected)

    def test_prepare_rows_program_executes_silently(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ns = rows_program()
        self.assertEqual(output.getvalue(), "")
        self.assertIn("cell_payloads", ns)


if __name__ == "__main__":
    unittest.main()
