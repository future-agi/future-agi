import collections
import contextlib
import io
import json
import runpy
import sys
import tempfile
import types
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


def rows_program(program=reference.ROWS):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rows.py"
        path.write_text(program)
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


class CallReferenceTransport(ReferenceTransport):
    def app_python(self, program, arguments):
        if program not in (
            reference.CALL_PREPARE,
            reference.CALL_CHUNK,
            reference.CALL_VERIFY,
        ):
            return super().app_python(program, arguments)
        self.calls.append((program, arguments))
        if program == reference.CALL_PREPARE:
            self.prepared = True
            return {"ready": True}
        assert self.prepared
        start, stop = arguments["start"], arguments["stop"]
        if program == reference.CALL_CHUNK:
            if start == self.interrupt:
                raise RuntimeError("synthetic interrupted transaction")
            skipped = start in self.committed
            self.committed.add(start)
            return {"skipped": skipped}
        assert start in self.committed
        cohorts = collections.Counter(
            reference.call_cohort(ordinal) for ordinal in range(start, stop)
        )
        if self.corrupt and start == 0:
            cohorts[cohorts.most_common(1)[0][0]] -= 1
        return {"cohorts": {name: count for name, count in cohorts.items() if count}}


RELATIONS = ("test_execution", "scenario", "agent_version")
CALL_ATTNAMES = {
    name + "_id" if name in RELATIONS else name
    for name in reference.CALL_EXECUTION_FIELDS
}


class FakeQuery:
    """Strict stand-in for the few ORM calls the chunk program may make.

    Every write records its table; any other ORM call raises AttributeError.
    """

    def __init__(self, store, writes, table, keys=None):
        self.store, self.writes, self.table, self.keys = store, writes, table, keys

    def rows(self):
        stored = self.store.get(self.table, {})
        return [
            row
            for key, row in stored.items()
            if self.keys is None or key in self.keys
        ]

    def filter(self, pk__in):
        return FakeQuery(self.store, self.writes, self.table, set(pk__in))

    def count(self):
        return len(self.rows())

    def values_list(self, *names):
        return [
            tuple(row.pk if name == "pk" else getattr(row, name) for name in names)
            for row in self.rows()
        ]

    def bulk_create(self, objects, batch_size):
        self.writes.append((self.table, "bulk_create", len(objects)))
        self.store.setdefault(self.table, {}).update((o.pk, o) for o in objects)

    def bulk_update(self, objects, names, batch_size):
        self.writes.append((self.table, "bulk_update", len(objects)))
        for o in objects:
            for name in names:
                setattr(self.store[self.table][o.pk], name, getattr(o, name))

    def update(self, **values):
        self.writes.append((self.table, "update", len(self.rows())))


def fake_model(store, writes, table, names):
    fields = [
        SimpleNamespace(
            name=name,
            attname=name + "_id" if name in RELATIONS else name,
            primary_key=name == "id",
            get_internal_type=lambda: "Field",
        )
        for name in names
    ]

    class Row:
        _meta = SimpleNamespace(db_table=table, concrete_fields=fields)
        all_objects = SimpleNamespace(
            order_by=lambda: FakeQuery(store, writes, table)
        )

        def __init__(self, **values):
            self.pk = values.pop("pk", values.get("id"))
            for field in fields:
                setattr(self, field.attname, values.pop(field.attname, None))
            # A payload key that is not a model field fails here.
            assert not values, sorted(values)

    return Row


def run_call_chunk(models, arguments):
    def get_model(app, name):
        assert app == "simulate", app
        return models[name]

    django = types.ModuleType("django")
    django_apps = types.ModuleType("django.apps")
    django_apps.apps = SimpleNamespace(get_model=get_model)
    django_db = types.ModuleType("django.db")
    django_db.connection = SimpleNamespace()
    django_db.transaction = SimpleNamespace(atomic=contextlib.nullcontext)
    django_models = types.ModuleType("django.db.models")
    django_models.Count = None
    fake = {
        "django": django,
        "django.apps": django_apps,
        "django.db": django_db,
        "django.db.models": django_models,
    }
    output = io.StringIO()
    with mock.patch.dict(sys.modules, fake), contextlib.redirect_stdout(output):
        exec(compile(reference.CALL_CHUNK, "<call-chunk>", "exec"), {"a": arguments})
    return json.loads(output.getvalue())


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


class CallExecutionReferenceTests(unittest.TestCase):
    def test_calls_hang_off_the_fixture_executions(self):
        program = rows_program(reference.CALL_ROWS)
        calls = []
        for start in range(0, 10000, reference.CHUNK_ROWS):
            rows = program["call_payloads"](start, start + reference.CHUNK_ROWS)
            self.assertEqual(set(rows), {"Call"})
            calls += rows["Call"]
        executions = {row["id"]: row for row in program["payloads"](0, 2500)[0]["Test"]}
        self.assertEqual(len({row["id"] for row in calls}), 10000)
        self.assertFalse({row["id"] for row in calls} & set(executions))
        for ordinal, row in enumerate(calls):
            execution = executions[row["test_execution_id"]]
            self.assertEqual(
                row["test_execution_id"],
                program["identity"]("test", ordinal // reference.CALLS_PER_EXECUTION),
            )
            self.assertIn(str(row["scenario_id"]), execution["scenario_ids"])
            self.assertLessEqual(execution["started_at"], row["created_at"])
            self.assertLess(row["created_at"], row["completed_at"])
            self.assertLessEqual(row["completed_at"], execution["completed_at"])
            self.assertLessEqual(row["completed_at"], row["updated_at"])
            if row["started_at"] is not None:
                self.assertLessEqual(row["created_at"], row["started_at"])
                self.assertEqual(row["ended_at"], row["completed_at"])
                elapsed = row["ended_at"] - row["started_at"]
                self.assertEqual(row["duration_seconds"], elapsed.total_seconds())
                self.assertGreater(row["duration_seconds"], 0)
            self.assertEqual(
                row["simulation_call_type"] + ":" + row["status"],
                reference.call_cohort(ordinal),
            )
            self.assertEqual(
                row["call_metadata"],
                {
                    "qualification_reference": "call_execution",
                    "fixture_ordinal": ordinal,
                    "eval_completed": True,
                },
            )
            self.assertEqual(
                row["phone_number"] is None, row["simulation_call_type"] == "text"
            )
            self.assertLessEqual(len(row["phone_number"] or ""), 20)
            self.assertEqual(row["started_at"] is None, row["status"] == "cancelled")
            self.assertLessEqual(set(row), CALL_ATTNAMES)
        for ordinal in (0, 7, 99999, 100000, 100007):
            (execution,) = program["payloads"](ordinal, ordinal + 1)[0]["Test"]
            start = ordinal * reference.CALLS_PER_EXECUTION
            stop = start + reference.CALLS_PER_EXECUTION
            calls = program["call_payloads"](start, stop)
            for call in calls["Call"]:
                self.assertLessEqual(execution["started_at"], call["created_at"])
                self.assertLessEqual(call["completed_at"], execution["completed_at"])

    def test_call_plan_matches_every_call_cohort(self):
        rows = 4 * reference.BLOCK_ROWS + 10003
        counted = collections.Counter(
            reference.call_cohort(ordinal) for ordinal in range(rows)
        )
        plan = reference.call_execution_reference_plan(rows)
        self.assertEqual(plan, {name: counted[name] for name in reference.CALL_COHORTS})
        self.assertEqual(sum(plan.values()), rows)
        floor = reference.call_execution_reference_plan(100000)
        self.assertTrue(all(floor.values()))
        # The per-status totals the developer guide states for 100,000 calls.
        self.assertEqual(
            {
                status: sum(floor[kind + ":" + status] for kind in ("voice", "text"))
                for status in reference.COHORTS
            },
            {"completed": 76875, "failed": 20625, "cancelled": 2500},
        )
        program = rows_program(reference.CALL_ROWS)
        for ordinal in range(0, 2 * rows, 997):
            self.assertEqual(
                ":".join(program["call_shape"](ordinal)), reference.call_cohort(ordinal)
            )

    def test_call_programs_compile_and_leave_test_execution_programs_alone(self):
        for program in (
            reference.CALL_PREPARE,
            reference.CALL_CHUNK,
            reference.CALL_VERIFY,
        ):
            compile(
                shipping.DJANGO_PREFIX + program,
                "<call-execution-product-operation>",
                "exec",
            )
        self.assertIn("mapped==columns", reference.CALL_PREPARE)
        # The read-only helper lives in the shared prefix, so check that the
        # VERIFY-specific part opens its transaction read-only before any read.
        verify = reference.CALL_VERIFY[len(reference.CALL_COMMON) :]
        self.assertTrue(reference.CALL_VERIFY.startswith(reference.CALL_COMMON))
        self.assertIn("with transaction.atomic():\n    read_only()", verify)
        self.assertLess(verify.index("read_only()"), verify.index("instances("))
        for program in (reference.PREPARE, reference.CHUNK, reference.VERIFY):
            self.assertNotIn("call_payloads", program)

    def test_call_fixture_writes_only_the_call_execution_table(self):
        store, writes = {}, []
        tables = {
            "Scenarios": ("simulate_scenarios", ["id"]),
            "TestExecution": ("simulate_test_execution", ["id"]),
            "CallExecution": ("simulate_call_execution", reference.CALL_EXECUTION_FIELDS),
        }
        models = {
            name: fake_model(store, writes, table, names)
            for name, (table, names) in tables.items()
        }
        arguments = dict(CONTEXT, rows=100002)
        for start, stop in ((0, 2500), (100000, 100002)):
            self.assertEqual(
                run_call_chunk(models, dict(arguments, start=start, stop=stop)),
                {"skipped": False},
            )
        table = "simulate_call_execution"
        self.assertEqual(
            writes,
            [
                (table, "bulk_create", 2500),
                (table, "bulk_update", 2500),
                (table, "bulk_create", 2),
                (table, "bulk_update", 2),
            ],
        )
        self.assertEqual(set(store), {table})
        self.assertEqual(len(store[table]), 2502)
        # A replay only re-checks the committed rows.
        self.assertEqual(
            run_call_chunk(models, dict(arguments, start=0, stop=2500)),
            {"skipped": True},
        )
        self.assertEqual(len(writes), 4)
        # PREPARE and VERIFY call no write path; CHUNK writes only call_payloads.
        for program in (reference.CALL_PREPARE, reference.CALL_VERIFY):
            self.assertTrue(program.startswith(reference.CALL_COMMON))
            body = program[len(reference.CALL_COMMON) :]
            for token in (
                "write_chunk(",
                "bulk_create",
                "bulk_update",
                ".save(",
                ".create(",
                ".update(",
                ".delete(",
                ".add(",
                "get_or_create",
                "INSERT",
                "DELETE",
            ):
                self.assertNotIn(token, body)
        self.assertEqual(
            reference.CALL_CHUNK[len(reference.CALL_COMMON) :].strip(),
            "print(json.dumps(dict(skipped=write_chunk(call_payloads(*bounds())))))",
        )

    def test_call_fixture_seeds_a_latest_stable_source_without_target_only_fields(self):
        # v1.66.0, the latest-stable source, predates simulate/0171. Its call
        # model is the reviewed inventory without the target-only fields.
        import ast
        import subprocess

        from deploy.tests.test_update_usage_pending_scope import V1_66_0

        raw = subprocess.check_output(
            ["git", "-C", str(rehearsal.ROOT), "show",
             V1_66_0 + ":futureagi/simulate/models/test_execution.py"],
            text=True,
        )
        call = next(node for node in ast.parse(raw).body
                    if isinstance(node, ast.ClassDef) and node.name == "CallExecution")
        def field_call(value):
            # Deprecated(models.IntegerField(...)) is still a mapped field.
            if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and value.func.id == "Deprecated" and value.args):
                value = value.args[0]
            return (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                    and value.func.attr.endswith(("Field", "ForeignKey")))

        declared = {
            statement.targets[0].id
            for statement in call.body
            if isinstance(statement, ast.Assign) and field_call(statement.value)
        }
        base = {"id", "created_at", "updated_at", "deleted", "deleted_at"}
        target_only = set(reference.CALL_EXECUTION_TARGET_ONLY_FIELDS)
        self.assertLessEqual(target_only, set(reference.CALL_EXECUTION_FIELDS))
        self.assertEqual(base | declared, set(reference.CALL_EXECUTION_FIELDS) - target_only)
        self.assertIn(
            "in (reviewed,reviewed-set(CALL_EXECUTION_TARGET_ONLY_FIELDS))",
            reference.CALL_PREPARE,
        )
        # The payloads fit a source model without those fields: the fake model
        # rejects any payload key that is not one of its fields.
        store, writes = {}, []
        names = [name for name in reference.CALL_EXECUTION_FIELDS if name not in target_only]
        models = {
            "Scenarios": fake_model(store, writes, "simulate_scenarios", ["id"]),
            "TestExecution": fake_model(store, writes, "simulate_test_execution", ["id"]),
            "CallExecution": fake_model(store, writes, "simulate_call_execution", names),
        }
        self.assertEqual(
            run_call_chunk(models, dict(CONTEXT, rows=100000, start=0, stop=2500)),
            {"skipped": False},
        )
        self.assertEqual(len(store["simulate_call_execution"]), 2500)

    def seed(self, driver, rows=100000, parent=True):
        if parent:
            driver._test_execution_reference = dict(CONTEXT, rows=rows)
        reference.seed_call_execution_reference(
            driver, rows, prefix="", producer=rehearsal
        )

    def test_registered_scale_prepares_then_seeds_and_verifies_in_bounds(self):
        driver = CallReferenceTransport()
        self.seed(driver, 100002)
        self.assertEqual(
            [program for program, _ in driver.calls],
            [reference.CALL_PREPARE]
            + [reference.CALL_CHUNK] * 41
            + [reference.CALL_VERIFY] * 41,
        )
        # Credentials and headers are never forwarded.
        self.assertEqual(driver.calls[0][1], dict(CONTEXT, rows=100002))
        for _, arguments in driver.calls:
            self.assertLessEqual(
                set(arguments), set(CONTEXT) | {"rows", "start", "stop"}
            )
        (operation,) = driver.corpus["reference_seed_operations"]
        self.assertEqual(operation["operation"], "call_execution_reference_fixture")
        self.assertEqual(operation["counts"], {"simulate_call_execution": 100002})
        self.assertEqual(
            operation["cohorts"], reference.call_execution_reference_plan(100002)
        )
        driver.calls.clear()
        self.seed(driver, 100002)
        self.assertEqual(
            [program for program, _ in driver.calls], [reference.CALL_VERIFY] * 41
        )
        self.assertEqual(len(driver.corpus["reference_seed_operations"]), 1)

    def test_missing_or_foreign_test_execution_fixture_refuses_before_any_call(self):
        for parent in (
            None,
            dict(CONTEXT, rows=100001),
            dict(CONTEXT, rows=100000, namespace="another-namespace"),
        ):
            driver = CallReferenceTransport()
            if parent is not None:
                driver._test_execution_reference = parent
            with self.subTest(parent=parent):
                with self.assertRaisesRegex(
                    rehearsal.ManualRelease, "high_volume_reference_unavailable"
                ):
                    self.seed(driver, parent=False)
                self.assertEqual(driver.calls, [])
                self.assertFalse(driver.corpus)

    def test_interrupted_seed_replays_committed_chunks_and_refuses_bad_verification(
        self,
    ):
        driver = CallReferenceTransport()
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
            reference.call_execution_reference_plan(100000),
        )

    def test_invalid_scale_or_context_leaves_database_untouched(self):
        driver = CallReferenceTransport()
        for rows in (True, 99999, 100000001):
            with self.subTest(rows=rows):
                with self.assertRaisesRegex(
                    rehearsal.ManualRelease, "high_volume_reference_unavailable"
                ):
                    self.seed(driver, rows)
        del driver.witnesses.namespaces["source"]["headers"]["X-Workspace-Id"]
        with self.assertRaisesRegex(
            rehearsal.ManualRelease, "high_volume_reference_unavailable"
        ):
            self.seed(driver)
        self.assertEqual(driver.calls, [])
