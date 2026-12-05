"""The record of what each shard collected, the comparison, and their workflow wiring."""

import collections
import contextlib
import datetime
import hashlib
import importlib.util
import io
import itertools
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
CI = ROOT / "futureagi/.ci"
WORKFLOW = (ROOT / ".github/workflows/backend-ci.yml").read_text(encoding="utf-8")


def load(name):
    spec = importlib.util.spec_from_file_location(name, CI / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = load("check_collected_ids")
try:
    plugin = load("collected_ids")
except ImportError:  # the plan job runs these tests before pytest is installed
    plugin = None


class CheckTest(unittest.TestCase):
    def check(self, expected, *records):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for number, lines in enumerate(records):
                path = pathlib.Path(directory) / f"record-{number}.txt"
                path.write_text(
                    "".join(line + "\n" for line in lines), encoding="utf-8"
                )
                paths.append(str(path))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = checker.main(["check", str(expected), *paths])
        return code, out.getvalue()

    def test_equal_records_pass(self):
        record = ["aa a.py::one", "bb a.py::two"]
        code, out = self.check(3, record, record, record)
        self.assertEqual(code, 0)
        self.assertIn("3 shards collected the same 2 tests in the same order", out)

    def test_equal_records_are_compared_by_digest_and_only_one_is_loaded(self):
        # 40 shards each upload a record of about 10 MB.
        record = [f"{n:02x} a.py::t{n}" for n in range(50)]
        loaded = []
        real = checker.read
        checker.read = lambda path: loaded.append(path) or real(path)
        try:
            code, out = self.check(4, record, record, record, record)
            self.assertEqual(code, 0)
            self.assertIn("4 shards collected the same 50 tests in the same order", out)
            self.assertEqual(len(loaded), 1)
            # Records that differ are all loaded, to name the difference.
            loaded.clear()
            code, out = self.check(3, record, record, record[:-1] + ["zz a.py::other"])
            self.assertEqual(code, 1)
            self.assertEqual(len(loaded), 3)
            self.assertIn("in 1 of 3 shards: a.py::other", out)
        finally:
            checker.read = real

    def test_a_difference_after_the_first_digest_block_fails(self):
        # The digest reads 1 MiB at a time; the only difference sits in the
        # second block of an otherwise equal record.
        record = [f"{n:08x} a.py::test_case_{n:06d}" for n in range(40000)]
        self.assertGreater(sum(len(line) + 1 for line in record), 1 << 20)
        late = list(record)
        late[-1] = late[-1][:9] + "a.py::test_other"
        code, out = self.check(3, record, record, late)
        self.assertEqual(code, 1)
        self.assertIn("in 1 of 3 shards: a.py::test_other", out)

    def test_the_same_tests_in_another_order_fail(self):
        # pytest-split breaks ties between equal times by position.
        code, out = self.check(
            2, ["aa a.py::one", "bb a.py::two"], ["bb a.py::two", "aa a.py::one"]
        )
        self.assertEqual(code, 1)
        self.assertIn("position 1: a.py::one", out)
        self.assertIn("in a different order", out)
        self.assertIn("re-run all jobs", out)

    def test_an_id_that_differs_between_shards_fails_and_is_named(self):
        code, out = self.check(
            2,
            ["aa a.py::one", "c1 a.py::case[5d96895e]"],
            ["aa a.py::one", "c2 a.py::case[caec3f69]"],
        )
        self.assertEqual(code, 1)
        self.assertIn("in 1 of 2 shards: a.py::case[5d96895e]", out)
        self.assertIn("in 1 of 2 shards: a.py::case[caec3f69]", out)
        self.assertNotIn("a.py::one", out)
        self.assertIn("::error title=Shards collected different tests::2 test ids", out)

    def test_a_missing_record_fails(self):
        record = ["aa a.py::one"]
        code, out = self.check(3, record, record)
        self.assertEqual(code, 1)
        self.assertIn("found 2 records for 3 shards", out)

    def test_one_shard_alone_proves_nothing(self):
        self.assertEqual(self.check(1, ["aa a.py::one"])[0], 1)

    def test_records_of_nothing_fail(self):
        self.assertEqual(self.check(2, [], [])[0], 1)
        # One shard with nothing is enough.
        code, out = self.check(2, ["aa a.py::one"], [])
        self.assertEqual(code, 1)
        self.assertIn("collected no test at all", out)

    def test_an_id_every_shard_holds_twice_is_equal(self):
        record = ["aa a.py::one", "aa a.py::one"]
        self.assertEqual(self.check(2, record, record)[0], 0)
        self.assertEqual(self.check(2, record, record[:1])[0], 1)


def key(nodeid):
    """collected_ids.node_key: the full sha256 of a test id."""
    return hashlib.sha256(nodeid.encode()).hexdigest()


def record_line(nodeid):
    return f"{key(nodeid)[:24]} {nodeid}"


PASSED = [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]


class LegsCheckTest(unittest.TestCase):
    """The collection job's verdict on the shards' artifact directories."""

    TESTS = ["a.py::one", "a.py::two", "b.py::three", "c.py::four", "c.py::five"]
    # main: a.py to shard 1, b.py to shard 2, c.py split by test (four in 1,
    # everything else of it in its home, 2). metrics: whole files only.
    PLAN = {
        "schema": 1,
        "suites": {
            "main": {
                "splits": 2,
                "files": {"a.py": 1, "b.py": 2},
                "split": {
                    "c.py": {
                        "home": 2,
                        "legs": [1, 2],
                        "items": {key("c.py::four")[:24]: 1},
                    }
                },
            },
            "metrics": {
                "splits": 2,
                "files": {"a.py": 2, "b.py": 1, "c.py": 1},
                "split": {},
            },
        },
    }
    LAYOUT = {
        ("main", 1): ["a.py::one", "a.py::two", "c.py::four"],
        ("main", 2): ["b.py::three", "c.py::five"],
        ("metrics", 1): ["b.py::three", "c.py::four", "c.py::five"],
        ("metrics", 2): ["a.py::one", "a.py::two"],
    }

    def setUp(self):
        self.temp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.text = checker.shard_plan.serialize(self.PLAN)

    def leg(
        self,
        run,
        suite,
        group,
        collected,
        *,
        ran=None,
        selection="files",
        plan=None,
        copy=None,
        inventory=None,
        exit_status="0\n",
    ):
        directory = run / f"collected-ids-{suite}-{group}"
        directory.mkdir()
        plan = self.text if plan is None else plan
        (directory / "shard-plan.json").write_text(plan if copy is None else copy)
        receipt = {"suite": suite, "group": group}
        if selection is not None:
            receipt["selection"] = selection
        if selection == "files":
            receipt["plan"] = hashlib.sha256(plan.encode()).hexdigest()
        (directory / "receipt.json").write_text(json.dumps(receipt))
        (directory / "collected-ids.txt").write_text(
            "".join(record_line(test) + "\n" for test in collected)
        )
        (directory / "terminal.jsonl").write_text(
            "".join(
                json.dumps([key(test), test, PASSED]) + "\n"
                for test in (collected if ran is None else ran)
            )
        )
        if group == 1:
            (directory / "inventory-ids.txt").write_text(
                "".join(
                    record_line(test) + "\n"
                    for test in (self.TESTS if inventory is None else inventory)
                )
            )
            (directory / "inventory-exit.txt").write_text(exit_status)
        return directory

    def check(self, layout=None, expected=None, **legs):
        """legs: per "suite_group" keyword, what that shard's directory differs in."""
        run = pathlib.Path(tempfile.mkdtemp(dir=self.temp))
        layout = self.LAYOUT if layout is None else layout
        directories = [
            self.leg(run, suite, group, collected, **legs.get(f"{suite}_{group}", {}))
            for (suite, group), collected in layout.items()
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = checker.main(
                [
                    "check",
                    "--legs",
                    str(len(directories) if expected is None else expected),
                    *map(str, directories),
                ]
            )
        return code, out.getvalue()

    def assert_fails(self, result, *messages):
        code, out = result
        self.assertEqual(code, 1, out)
        for message in messages:
            self.assertIn(message, out)

    def test_planned_shares_that_partition_each_suite_pass(self):
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn(
            "4 shards used shard plan "
            + hashlib.sha256(self.text.encode()).hexdigest()[:12],
            out,
        )
        self.assertIn("each suite's 5 collected tests were collected exactly once", out)

    def test_a_test_in_a_shard_the_plan_does_not_give_it_fails_by_name(self):
        layout = dict(self.LAYOUT)
        layout["main", 2] = layout["main", 2] + ["a.py::one"]
        self.assert_fails(
            self.check(layout),
            "main shard 2 collected a.py::one, which the plan gives shard 1",
            "main: a.py::one was collected 1 more time(s)",
            "::error title=Shards did not partition the suite::2 problems.",
        )
        # The split file's item belongs to its planned shard, not to the home.
        layout = dict(self.LAYOUT)
        layout["main", 1] = ["a.py::one", "a.py::two"]
        layout["main", 2] = ["b.py::three", "c.py::four", "c.py::five"]
        self.assert_fails(
            self.check(layout),
            "main shard 2 collected c.py::four, which the plan gives shard 1",
        )

    def test_a_test_no_shard_collected_fails_by_name(self):
        layout = dict(self.LAYOUT)
        layout["metrics", 1] = ["b.py::three", "c.py::five"]
        self.assert_fails(self.check(layout), "metrics: no shard collected c.py::four")

    def test_an_id_that_differs_between_processes_fails_on_both_sides(self):
        inventory = self.TESTS + ["a.py::case[caec3f69]"]
        layout = dict(self.LAYOUT)
        layout["main", 1] = layout["main", 1] + ["a.py::case[5d96895e]"]
        layout["metrics", 2] = layout["metrics", 2] + ["a.py::case[caec3f69]"]
        self.assert_fails(
            self.check(
                layout,
                main_1={"inventory": inventory},
                metrics_1={"inventory": inventory},
            ),
            "main: no shard collected a.py::case[caec3f69]",
            "main: a.py::case[5d96895e] was collected 1 more time(s)",
            "a random value in a parametrize list",
        )

    def test_the_suites_unsharded_collections_must_hold_the_same_tests(self):
        layout = dict(self.LAYOUT)
        layout["metrics", 1] = ["b.py::three", "c.py::four"]
        self.assert_fails(
            self.check(layout, metrics_1={"inventory": self.TESTS[:-1]}),
            "in 1 of 2 unsharded collections: c.py::five",
        )

    def test_a_shard_may_run_only_tests_it_collected(self):
        self.assert_fails(
            self.check(main_2={"ran": ["b.py::three", "a.py::one"]}),
            "main shard 2 ran a.py::one, which it did not collect",
        )

    def test_a_failed_unsharded_collection_proves_nothing(self):
        self.assert_fails(
            self.check(main_1={"exit_status": "1\n"}),
            "main: the unsharded collection failed",
        )
        self.assert_fails(
            self.check(main_1={"inventory": []}, metrics_1={"inventory": []}),
            "main: the unsharded collection holds no test",
        )

    def test_shards_that_chose_their_tests_differently_fail(self):
        self.assert_fails(
            self.check(main_2={"selection": "pytest-split"}),
            "::error title=Shards chose their tests differently::3 of 4 shards",
        )

    def test_every_shard_used_the_one_plan_it_names(self):
        other = checker.shard_plan.serialize(
            {**self.PLAN, "suites": {"metrics": self.PLAN["suites"]["metrics"]}}
        )
        self.assert_fails(
            self.check(main_2={"plan": other}),
            "the shards used 2 different shard plans",
        )
        self.assert_fails(
            self.check(main_2={"copy": other}),
            "collected-ids-main-2: its shard plan does not match its receipt",
        )
        self.assert_fails(
            self.check(main_2={"selection": "files", "plan": "{}"}),
            "the shards used 2 different shard plans",
        )

    def test_every_planned_shard_has_a_record(self):
        self.assert_fails(self.check(expected=5), "found 4 records for 5 shards")
        layout = dict(self.LAYOUT)
        del layout["metrics", 2]
        self.assert_fails(
            self.check(layout), "metrics: records for shards [1], the plan has 2"
        )
        self.assert_fails(
            self.check(main_2={"selection": "sideways"}),
            "unreadable shard receipt: unknown leg selection 'sideways'",
        )

    def test_without_the_plan_every_shard_holds_the_same_record(self):
        # Receipts that name no selection come from shards that collected the
        # whole suite: the original equal-records check, unchanged.
        everything = dict.fromkeys(self.LAYOUT, self.TESTS)
        whole = {f"{s}_{g}": {"selection": None} for s, g in self.LAYOUT}
        code, out = self.check(everything, **whole)
        self.assertEqual(code, 0, out)
        self.assertIn("4 shards collected the same 5 tests in the same order", out)
        uneven = dict(everything)
        uneven["main", 2] = self.TESTS[:-1]
        self.assert_fails(self.check(uneven, **whole), "in 3 of 4 shards: c.py::five")


@unittest.skipUnless(plugin, "the plugin needs pytest")
@unittest.skipUnless(plugin, "needs pytest")
class UrlconfPreloadTest(unittest.TestCase):
    def run_hook(self, collectonly=False, configured=True, modules=True):
        calls = []

        class Resolver:
            @property
            def url_patterns(self):
                calls.append("resolve")
                return []

        stubs = {}
        if modules:
            conf = type(sys)("django.conf")
            conf.settings = type("S", (), {"configured": configured})()
            urls = type(sys)("django.urls")
            urls.get_resolver = Resolver
            context = type(sys)("tfc.middleware.workspace_context")
            context.clear_workspace_context = lambda: calls.append("clear")
            stubs = {
                "django": type(sys)("django"),
                "django.conf": conf,
                "django.urls": urls,
                "tfc": type(sys)("tfc"),
                "tfc.middleware": type(sys)("tfc.middleware"),
                "tfc.middleware.workspace_context": context,
            }
        else:
            stubs = dict.fromkeys(
                ["django", "django.conf", "django.urls", "tfc.middleware"]
            )
        option = type("O", (), {"collectonly": collectonly})()
        session = type("Session", (), {"config": type("C", (), {"option": option})()})
        with patch.dict(sys.modules, stubs):
            plugin.pytest_collection_finish(session)
        return calls

    def test_clears_the_context_then_imports_the_urlconf(self):
        self.assertEqual(self.run_hook(), ["clear", "resolve"])

    def test_does_nothing_when_only_collecting(self):
        self.assertEqual(self.run_hook(collectonly=True), [])

    def test_does_nothing_without_django(self):
        self.assertEqual(self.run_hook(modules=False), [])
        self.assertEqual(self.run_hook(configured=False), [])


class RecordTest(unittest.TestCase):
    def test_the_record_keeps_the_collection_order_and_tells_long_ids_apart(self):
        long = "a.py::case[" + "x" * 5000
        ids = [long + "1]", "b.py::two", long + "2]"]
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "ids.txt"
            plugin.record(iter(ids), path)
            lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [line.partition(" ")[2] for line in lines],
            [i[: plugin.SHOWN_ID_LENGTH] for i in ids],
        )
        self.assertEqual(len(set(lines)), 3)
        self.assertTrue(all(len(line) <= 25 + plugin.SHOWN_ID_LENGTH for line in lines))

    def test_a_collection_of_nothing_fails_the_check(self):
        # What the plugin really writes for no test, through the real checker.
        with tempfile.TemporaryDirectory() as directory:
            paths = [str(pathlib.Path(directory) / f"ids-{n}.txt") for n in (1, 2)]
            for path in paths:
                plugin.record(iter([]), path)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(checker.main(["check", "2", *paths]), 1)


class TerminalTest(unittest.TestCase):
    def test_each_planned_id_needs_a_complete_protocol_and_permitted_outcome(self):
        expected = [["a", "test_a", "pass"]]
        phases = [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]
        row = ["a", "test_a", phases]
        checker.check_terminals(expected, [row])
        checker.check_terminals(
            [["a", "test_a", "skip"]],
            [["a", "test_a", [["setup", "declared-skip"], ["teardown", "passed"]]]],
        )
        for rows in (
            [],
            [row, row],
            [["b", "other", phases]],
            [["a", "test_a", phases[:-1]]],
            [["a", "test_a", [["setup", "declared-skip"], ["teardown", "passed"]]]],
            [["a", "test_a", [["setup", "passed"], ["teardown", "runtime-skip"]]]],
            [["a", "test_a", [["setup", "runtime-skip"], ["teardown", "failed"]]]],
        ):
            with self.assertRaises(ValueError):
                checker.check_terminals(expected, rows)

    def test_runtime_skip_reporting_never_waives_parity(self):
        expected = [["a", "test_a", "pass"]]
        row = [
            "a",
            "test_a",
            [
                ["setup", "passed"],
                ["call", "runtime-skip", "missing service"],
                ["teardown", "passed"],
            ],
        ]
        for inventory, rows in (
            (expected, [row, row]),
            (expected + [["b", "test_b", "pass"]], [row]),
            (expected, [["other", *row[1:]]]),
        ):
            with self.assertRaises(ValueError):
                checker.check_terminals(inventory, rows)
        with tempfile.TemporaryDirectory() as temp:
            for enforce in (True, False):
                with self.subTest(enforce=enforce):
                    out = io.StringIO()
                    report = pathlib.Path(temp) / "skips.json"
                    summary = pathlib.Path(temp) / f"summary-{enforce}"
                    checker.check_terminals(expected, [row])
                    skips = [
                        dict(suite="main", group=3, **skip)
                        for skip in checker.runtime_skips([row])
                    ]
                    with (
                        contextlib.redirect_stdout(out),
                        (
                            self.assertRaisesRegex(ValueError, "1 eligible")
                            if enforce
                            else contextlib.nullcontext()
                        ),
                    ):
                        checker.report_runtime_skips(
                            skips,
                            enforce=enforce,
                            partial=False,
                            report_path=report,
                            summary_path=summary,
                            rules=[],
                        )
                    self.assertIn("::warning", out.getvalue())
                    self.assertIn("test_a: call: missing service", out.getvalue())
                    self.assertIn("| main | 3 | 1 | 0 | 1 |", summary.read_text())
                    self.assertEqual(
                        json.loads(report.read_text()),
                        {
                            "enforced": enforce,
                            "partial": False,
                            "tests": [
                                {
                                    "suite": "main",
                                    "group": 3,
                                    "id": "a",
                                    "test": "test_a",
                                    "skips": [
                                        {"phase": "call", "reason": "missing service"}
                                    ],
                                }
                            ],
                            "allowed": [],
                            "rule_problems": [],
                        },
                    )


class RuntimeSkipRulesTest(unittest.TestCase):
    """runtime-skips.json: the expected backend run-time skips, as bounded rules."""

    MEASURED = json.loads((CI / "fixtures/runtime-skips-measured.json").read_text())
    # A real merge group, an oss run: the private package is not checked out.
    MEASURED_OSS = json.loads(
        (CI / "fixtures/runtime-skips-measured-oss.json").read_text()
    )
    # The files whose rule entries #4296 retired: their suites now run.
    RETIRED = json.loads((CI / "fixtures/runtime-skips-retired.json").read_text())
    # Since #4296 this file's tests run against the CI ClickHouse sidecar,
    # which they seed themselves, so "no spans to plan against" cannot happen
    # on CI: it skipped 0 times in #4296's own run and its landing merge group
    # (artifact backend-runtime-skips 14893650282). Its rule is gone as well.
    HOURLY = "tracer/tests/test_hourly_aggregate_state_route_live_ch.py"
    # The measurement date; rules are read as of it so these tests do not age.
    DAY = datetime.date(2026, 11, 22)

    def rules(self, path=None, today=None):
        today = today or self.DAY
        if path is None:
            return checker.read_runtime_skip_rules(today=today)
        return checker.read_runtime_skip_rules(path, today=today)

    def rows(self, pairs, runs="internal"):
        # The measured run was an internal one (the private package checked out).
        out = []
        for number, (path, reason) in enumerate(pairs):
            # A pair may name an exact node id instead of a file.
            test = path if "::" in path else f"{path}::test_{number}"
            out.append(
                {
                    "suite": "main",
                    "group": 1,
                    "runs": runs,
                    "id": f"id-{number}",
                    "test": test,
                    "inventory_test": test,
                    "skips": [{"phase": "setup", "reason": reason}],
                }
            )
        return out

    def measured(self, needle):
        return next(
            p for p in self.MEASURED["pairs"] if needle in p["file"] + p["reason"]
        )

    def report(
        self,
        rows,
        rules=None,
        *,
        files=None,
        runs=("internal",),
        partial=False,
        collected=None,
    ):
        rules = self.rules() if rules is None else rules
        with tempfile.TemporaryDirectory() as temp:
            out = io.StringIO()
            report = pathlib.Path(temp) / "skips.json"
            summary = pathlib.Path(temp) / "summary.md"
            with contextlib.redirect_stdout(out):
                try:
                    checker.report_runtime_skips(
                        rows,
                        enforce=True,
                        partial=partial,
                        report_path=report,
                        summary_path=summary,
                        rules=rules,
                        runs=runs,
                        inventory_files=files,
                        collected=collected,
                    )
                    error = None
                except ValueError as exc:
                    error = str(exc)
            return (
                error,
                json.loads(report.read_text()),
                out.getvalue() + summary.read_text(),
            )

    DATASET_TEST = (
        "model_hub/tests/test_dataset_huggingface_api.py"
        "::TestCreateDatasetFromHuggingFaceE2E"
        "::test_create_dataset_creates_rows_with_integer_keys"
    )

    def measured_rows(self, measured=None, runs="internal"):
        # One row per measured test, so each file reaches its measured count.
        # The dataset skip is one known test, recorded by its node id.
        return self.rows(
            [
                (
                    self.DATASET_TEST
                    if pair["file"] == self.DATASET_TEST.split("::")[0]
                    else pair["file"],
                    pair["reason"],
                )
                for pair in (measured or self.MEASURED)["pairs"]
                for _ in range(pair["tests"])
            ],
            runs=runs,
        )

    def measured_files(self):
        return {pair["file"] for pair in self.MEASURED["pairs"]}

    def test_enforced_the_measured_skips_all_pass(self):
        # Every skipped test of a real Backend CI run on 22 Nov, plus the 16 of the
        # platform and ALK source lifecycle suites measured on 1 Dec, each under an
        # exact, ticketed, owned and expiring rule.
        self.assertEqual(self.MEASURED["total"], 284)
        error, report, _ = self.report(
            self.measured_rows(), files=self.measured_files()
        )
        self.assertIsNone(error)
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["rule_problems"], [])
        self.assertEqual(len(report["allowed"]), self.MEASURED["total"])

    def test_enforced_a_measured_oss_run_passes(self):
        # Every skipped test of a real merge group on 22 Nov. An oss run also
        # skips the tests that import the private package, under its own names.
        # It was measured before #4296 made the retired suites run; their skips
        # there had the same reasons and counts as on the internal run, and
        # none of those files imports the private package. They are left out,
        # and so are the hourly-state file's 2 skips (see HOURLY). What is
        # kept is exactly what #4296's landing merge group measured, file by
        # file: 274 skips (artifact backend-runtime-skips 14893650282).
        self.assertEqual(self.MEASURED_OSS["total"], 1818)
        retired = set(self.RETIRED["files"])
        self.assertEqual(len(retired), 46)
        self.assertNotIn(self.HOURLY, retired)
        retired.add(self.HOURLY)
        kept = {
            **self.MEASURED_OSS,
            "pairs": [
                p for p in self.MEASURED_OSS["pairs"] if p["file"] not in retired
            ],
        }
        dropped = self.MEASURED_OSS["total"] - sum(p["tests"] for p in kept["pairs"])
        self.assertEqual(dropped, 1542 + 2)
        error, report, _ = self.report(
            self.measured_rows(kept, runs="oss"),
            files={pair["file"] for pair in kept["pairs"]},
            runs=("oss",),
        )
        self.assertIsNone(error)
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["rule_problems"], [])
        self.assertEqual(len(report["allowed"]), self.MEASURED_OSS["total"] - dropped)

    def test_retired_suites_have_no_rule(self):
        # A skip in a file whose suite now runs is unexpected again.
        rules = self.rules()
        for path in [*self.RETIRED["files"], self.HOURLY]:
            with self.subTest(path=path):
                self.assertFalse(any(path in rule["files"] for rule in rules))

    def test_rules_are_exactly_the_measured_files_and_counts(self):
        rules = self.rules()
        measured = collections.Counter()
        for row in self.measured_rows():
            index = checker.allowing_rule(row, rules)
            if index is not None:
                measured[index, row["inventory_test"].split("::")[0]] += 1
        for index, rule in enumerate(rules):
            if rule.get("runs") == "oss":
                continue  # the measured run was internal
            with self.subTest(rule=rule["issue"], files=list(rule["files"])[:1]):
                if "varies" in rule:
                    # An upper bound: the file's collected tests, never fewer
                    # than skipped.
                    for path, bound in rule["files"].items():
                        self.assertLessEqual(measured[index, path], bound)
                    continue
                self.assertEqual(
                    rule["files"],
                    {
                        path: count
                        for (i, path), count in measured.items()
                        if i == index
                    },
                )
        # Only the live ClickHouse opt-in rule is left of TH-10617; chDB is
        # installed and its suites run.
        self.assertEqual(sum(rules[0]["files"].values()), 251)
        self.assertFalse(any("chdb" in rule["reason"] for rule in rules))

    def test_no_rule_covers_a_file_or_reason_that_was_not_measured(self):
        rules = self.rules()
        for rule in rules:
            self.assertTrue(rule["reason"].startswith("^"), rule["reason"])
            for path in rule["files"]:
                self.assertNotRegex(path, r"[*?\[\]]")
        self.assertTrue(rules[0]["reason"].endswith("$"))
        covered = self.measured("test_derived_metric_user_rules_clickhouse")
        for path, reason in (
            (
                "simulate/tests/test_new.py",
                "Skipped: owned ClickHouse sidecar not requested",
            ),
            (
                "tracer/tests/newpkg/test_x.py",
                "Skipped: could not import 'chdb': No module named 'chdb'",
            ),
            (
                "model_hub/tests/test_y.py",
                "Skipped: optional isolated ClickHouse engine",
            ),
            (covered["file"], covered["reason"] + " (also suffixed)"),
        ):
            with self.subTest(path=path):
                self.assertIsNone(
                    checker.allowing_rule(self.rows([(path, reason)])[0], rules)
                )

    def test_more_skips_in_a_file_than_were_measured_fail(self):
        pair = self.measured("test_derived_metric_user_rules_clickhouse")
        rows = self.rows([(pair["file"], pair["reason"])] * (pair["tests"] + 2))
        error, report, out = self.report(rows, files={pair["file"]})
        self.assertEqual(
            error,
            "2 eligible tests reported unexpected runtime skips; 1 runtime-skip rule problems",
        )
        self.assertEqual(len(report["allowed"]), pair["tests"])
        self.assertIn(
            f"{pair['tests'] + 2} tests skip under the rule for TH-10617",
            report["rule_problems"][0],
        )
        self.assertIn(f"above its measured {pair['tests']}", out)

    def test_a_new_skip_in_a_file_no_rule_covers_fails(self):
        rows = self.rows(
            [
                (
                    "model_hub/tests/test_new_feature.py",
                    "Skipped: could not import 'chdb': No module named 'chdb'",
                )
            ]
        )
        error, report, out = self.report(rows, files=set())
        self.assertEqual(
            error,
            "1 eligible tests reported unexpected runtime skips; 0 runtime-skip rule problems",
        )
        self.assertEqual(len(report["tests"]), 1)
        self.assertIn("model_hub/tests/test_new_feature.py", out)

    def test_a_new_reason_in_a_covered_file_fails(self):
        rows = self.rows(
            [
                (
                    "tracer/tests/test_derived_metric_user_rules_clickhouse.py",
                    "Skipped: database is not reachable",
                )
            ]
        )
        error, report, _ = self.report(rows, files=set())
        self.assertTrue(error.startswith("1 eligible"), error)
        self.assertEqual(
            report["tests"][0]["test"].split("::")[0],
            "tracer/tests/test_derived_metric_user_rules_clickhouse.py",
        )

    def test_every_skip_of_a_test_must_be_covered(self):
        pair = self.measured("test_derived_metric_user_rules_clickhouse")
        row = self.rows([(pair["file"], pair["reason"])])[0]
        row["skips"].append({"phase": "call", "reason": "Skipped: something else"})
        self.assertIsNone(checker.allowing_rule(row, self.rules()))

    def test_only_that_one_tests_measured_400_is_allowed(self):
        rules = self.rules()
        pair = self.measured("huggingface")
        allowed = self.rows([(self.DATASET_TEST, pair["reason"])])[0]
        self.assertIsNotNone(checker.allowing_rule(allowed, rules))
        # The same skip in another test of the file is unexpected.
        other_test = self.rows([(pair["file"], pair["reason"])])[0]
        self.assertIsNone(checker.allowing_rule(other_test, rules))
        # Another 400 in the same test is unexpected.
        for other in (
            pair["reason"].replace("model_type", "huggingface_dataset_split"),
            "Skipped: API returned 400: {'status': False, 'type': 'validation_error'}",
        ):
            row = self.rows([(self.DATASET_TEST, other)])[0]
            self.assertIsNone(checker.allowing_rule(row, rules), other)
        rule = rules[checker.allowing_rule(allowed, rules)]
        self.assertEqual(rule["tests"], [self.DATASET_TEST])
        self.assertEqual(rule["issue"], "TH-10618")

    def test_the_missing_table_rule_names_the_expected_tables(self):
        rules = self.rules()
        pairs = [
            p
            for p in self.MEASURED["pairs"]
            if "test_clickhouse_integration" in p["file"]
        ]
        self.assertEqual(len(pairs), 3)
        for pair in pairs:
            self.assertIsNotNone(
                checker.allowing_rule(
                    self.rows([(pair["file"], pair["reason"])])[0], rules
                )
            )
            for table in ("model_hub_cell", "simulate_call_execution"):
                other = pair["reason"].replace(f"'{table}'", "'model_hub_typo'")
                if other != pair["reason"]:
                    self.assertIsNone(
                        checker.allowing_rule(
                            self.rows([(pair["file"], other)])[0], rules
                        ),
                        other,
                    )

    def test_a_missing_module_rule_names_the_exact_module(self):
        rules = self.rules()
        pair = self.measured("dunning")
        for reason in (
            pair["reason"].replace(
                "No module named 'ee.cloud.billing.dunning'", "No module named 'stripe'"
            ),
            "Skipped: could not import 'ee.cloud.billing.invoice': No module named 'ee.cloud.billing.invoice'",
        ):
            self.assertIsNone(
                checker.allowing_rule(self.rows([(pair["file"], reason)])[0], rules),
                reason,
            )
        harness = self.measured("fi.alk")
        other = harness["reason"].replace(
            "No module named 'fi'", "No module named 'yaml'"
        )
        self.assertIsNone(
            checker.allowing_rule(self.rows([(harness["file"], other)])[0], rules)
        )

    def test_fork_and_internal_skips_each_need_a_ticket_owner_and_expiry(self):
        rules = self.rules()
        pair = self.measured("dunning")
        # An oss run has no ee/cloud at all, so Python names the missing parent.
        oss_pair = next(
            p for p in self.MEASURED_OSS["pairs"] if "dunning" in p["reason"]
        )
        self.assertEqual(oss_pair["file"], pair["file"])
        self.assertTrue(oss_pair["reason"].endswith("No module named 'ee.cloud'"))
        fork = checker.allowing_rule(
            self.rows([(pair["file"], oss_pair["reason"])], runs="oss")[0], rules
        )
        internal = checker.allowing_rule(
            self.rows([(pair["file"], pair["reason"])], runs="internal")[0], rules
        )
        self.assertEqual(rules[fork].get("runs"), "oss")
        self.assertEqual(rules[internal].get("runs"), "internal")
        for index in (fork, internal):
            self.assertEqual(rules[index]["issue"], "TH-10618")
            self.assertTrue(rules[index]["owner"].strip())
        # Each run kind's reason is allowed only on that kind of run.
        for reason, runs in (
            (pair["reason"], "oss"),
            (oss_pair["reason"], "internal"),
        ):
            self.assertIsNone(
                checker.allowing_rule(
                    self.rows([(pair["file"], reason)], runs=runs)[0], rules
                ),
                runs,
            )

    def test_every_committed_rule_expires_within_45_days_of_the_measurement(self):
        for rule in self.rules():
            days = (datetime.date.fromisoformat(rule["expires"]) - self.DAY).days
            self.assertTrue(0 <= days <= checker.MAX_RUNTIME_SKIP_DAYS, rule)
            self.assertTrue(rule["issue"].startswith("TH-"), rule)
            self.assertTrue(rule["owner"].strip(), rule)

    def test_an_expired_rule_allows_nothing_and_fails_the_check(self):
        pair = self.measured("test_derived_metric_user_rules_clickhouse")
        rules = self.rules(today=datetime.date(2027, 1, 7))
        self.assertTrue(all(rule["expired"] for rule in rules))
        error, report, out = self.report(
            self.rows([(pair["file"], pair["reason"])]), rules=rules, files=set()
        )
        self.assertEqual(
            error,
            "1 eligible tests reported unexpected runtime skips; 1 runtime-skip rule problems",
        )
        self.assertEqual(report["allowed"], [])
        self.assertIn("expired on 2027-01-06", report["rule_problems"][0])
        self.assertIn("::error title=Backend run-time skip rule::", out)

    def test_a_scheduled_rule_file_that_matched_nothing_fails(self):
        rules = self.rules()
        pair = self.measured("NLTK")
        cases = (
            ({pair["file"]}, False, ("internal",), 1),  # scheduled, complete, same kind
            (set(), False, ("internal",), 0),  # not in this run's inventory
            ({pair["file"]}, True, ("internal",), 0),  # partial evidence
        )
        for files, partial, runs, problems in cases:
            with self.subTest(files=files, partial=partial):
                error, report, _ = self.report(
                    [], rules=rules, files=files, runs=runs, partial=partial
                )
                self.assertEqual(len(report["rule_problems"]), problems)
                self.assertEqual(error is not None, bool(problems))
        # On an internal run only the internal rule for the billing file is
        # judged; the fork-only rule for the same file is not.
        oss = next(rule for rule in rules if rule.get("runs") == "oss")
        _, report, _ = self.report(
            [], rules=rules, files=set(oss["files"]), runs=("internal",)
        )
        self.assertEqual(len(report["rule_problems"]), 1)
        self.assertIn("(internal runs) matched nothing", report["rule_problems"][0])

    def test_a_varying_rule_is_an_upper_bound_from_the_inventory(self):
        # No committed rule varies today: the last one (the hourly-state file)
        # went once its tests ran on the CI sidecar. The mechanism stays, so
        # it is exercised with a rule of the same shape.
        self.assertFalse(any("varies" in rule for rule in self.rules()))
        path = "tracer/tests/test_shared_table_example.py"
        reason = "Skipped: test ClickHouse has no spans to plan against"
        rules = self.rules(
            self.rule_file(
                [
                    {
                        "files": {path: 8},
                        "varies": "The skip depends on spans other tests leave.",
                        "reason": f"^{re.escape(reason)}$",
                        "why": "Earlier tests on the shard decide it.",
                        "issue": "TH-1",
                        "owner": "tracer",
                        "expires": "2027-01-06",
                    }
                ]
            )
        )
        (rule,) = rules
        ((path, bound),) = rule["files"].items()
        self.assertEqual(bound, 8)
        collected = {path: bound}
        for skipped, unexpected, problems in (
            (0, 0, 0),
            (1, 0, 0),
            (2, 0, 0),
            (8, 0, 0),
            (9, 1, 1),
        ):
            with self.subTest(skipped=skipped):
                error, report, out = self.report(
                    self.rows([(path, reason)] * skipped),
                    rules,
                    files={path},
                    collected=collected,
                )
                self.assertEqual(len(report["tests"]), unexpected)
                self.assertEqual(len(report["rule_problems"]), problems)
                self.assertEqual(error is not None, bool(unexpected or problems))
                if problems:
                    self.assertIn("above its bound 8", report["rule_problems"][0])
        self.assertIn("(of up to 8 collected)", out)
        # The bound is what the inventory collects there, checked on each run.
        _, report, _ = self.report([], rules, files={path}, collected={path: 9})
        self.assertEqual(
            report["rule_problems"],
            [
                f"{path}: the rule for {rule['issue']} bounds it at 8 tests, but the inventory collected 9"
            ],
        )
        # A run that did not schedule the file says nothing about it.
        _, report, _ = self.report([], rules, files=set(), collected={})
        self.assertEqual(report["rule_problems"], [])

    def test_counts_are_judged_only_on_a_complete_run(self):
        pair = self.measured("test_derived_metric_user_rules_clickhouse")
        rows = self.rows([(pair["file"], pair["reason"])] * (pair["tests"] + 2))
        error, report, _ = self.report(rows, files={pair["file"]}, partial=True)
        # Partial evidence lists the skips and never fails on counts.
        self.assertIsNone(error)
        self.assertTrue(report["partial"])
        self.assertEqual(report["rule_problems"], [])
        self.assertEqual(len(report["tests"]), 2)

    def test_a_skip_is_allowed_only_for_the_path_the_inventory_recorded(self):
        rules = self.rules()
        pair = self.measured("test_derived_metric_user_rules_clickhouse")
        row = self.rows([(pair["file"], pair["reason"])])[0]
        row.pop("inventory_test")
        self.assertIsNone(checker.allowing_rule(row, rules))
        row["test"] = pair["file"] + "::test_x"
        checker.bind_to_inventory(
            [row],
            {"main": [[row["id"], "model_hub/tests/test_other.py::test_x", "pass"]]},
        )
        self.assertIsNone(checker.allowing_rule(row, rules))
        checker.bind_to_inventory(
            [row], {"main": [[row["id"], pair["file"] + "::test_x", "pass"]]}
        )
        self.assertIsNotNone(checker.allowing_rule(row, rules))

    def test_the_summary_counts_every_recorded_skip_per_shard(self):
        pair = self.measured("NLTK")
        error, _, out = self.report(
            self.rows([(pair["file"], pair["reason"])]), files={pair["file"]}
        )
        self.assertIsNone(error)
        self.assertIn("Backend runtime skips: 1 (1 allowed, 0 unexpected)", out)
        self.assertIn("| main | 1 | 1 | 1 | 0 |", out)
        self.assertNotIn("| All | All | 0", out)

    def rule_file(self, rules):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = pathlib.Path(directory.name) / "rules.json"
        path.write_text(json.dumps(rules))
        return path

    def test_problems_and_annotations_are_escaped(self):
        good = {
            "files": {"a/tests/test_a.py": 1},
            "reason": "^x$",
            "why": "100%\nsecond line",
            "issue": "TH-1",
            "owner": "a",
            "expires": "2026-12-01",
        }
        rules = self.rules(self.rule_file([good]))
        _, _, out = self.report([], rules=rules, files={"a/tests/test_a.py"})
        self.assertIn(
            "::error title=Backend run-time skip rule::a/tests/test_a.py: the rule for TH-1 matched nothing",
            out,
        )

    def test_the_rule_file_is_strict(self):
        good = {
            "files": {"a/tests/test_a.py": 1},
            "reason": "^x$",
            "why": "y",
            "issue": "TH-1",
            "owner": "a",
            "expires": "2026-12-01",
        }
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "rules.json"
            for bad in (
                "{",
                "{}",
                json.dumps([{**good, "why": " "}]),
                json.dumps([{**good, "reason": "("}]),
                json.dumps(
                    [
                        {k: v for k, v in good.items() if k != "issue"}
                        | {"why": "Optional by design"}
                    ]
                ),
                json.dumps([{**good, "owner": " "}]),
                json.dumps([{k: v for k, v in good.items() if k != "expires"}]),
                json.dumps([{**good, "expires": "2027-01-07"}]),  # 46 days after DAY
                json.dumps([{**good, "expires": "1 Jan 2027"}]),
                json.dumps([{**good, "reason": "x"}]),  # unanchored
                json.dumps([{**good, "files": "a/tests/*.py"}]),
                json.dumps([{**good, "files": {"a/tests/*.py": 1}}]),
                json.dumps([{**good, "files": {"a/tests/test_a.py": 0}}]),
                json.dumps([{**good, "files": {}}]),
                json.dumps([{**good, "issue": 7}]),
                json.dumps([{**good, "runs": "both"}]),
                json.dumps([{**good, "tests": "a/tests/test_a.py::t"}]),
                json.dumps([{**good, "tests": []}]),
                json.dumps([{**good, "tests": ["b/tests/test_b.py::t"]}]),
                json.dumps([{**good, "tests": ["a/tests/test_a.py"]}]),
                json.dumps([{**good, "tests": ["a/tests/test_a.py::test_*"]}]),
                json.dumps([{**good, "varies": " "}]),
                json.dumps([{**good, "varies": True}]),
            ):
                path.write_text(bad)
                with self.assertRaises((ValueError, re.error), msg=bad):
                    self.rules(path)
            path.write_text(
                json.dumps(
                    [
                        good,
                        {
                            **good,
                            "expires": "2027-01-06",
                            "runs": "oss",
                            "tests": ["a/tests/test_a.py::TestA::test_a[1-x]"],
                        },
                        {**good, "varies": "rows other tests leave"},
                    ]
                )
            )
            self.assertEqual(len(self.rules(path)), 3)

    def test_a_malformed_inventory_row_is_caught_once_at_ingest(self):
        self.assertFalse(checker.malformed_inventory([["a", "t.py::test_a", "pass"]]))
        for bad in (
            [["a", "t.py::test_a"]],
            [["a", 7, "pass"]],
            "rows",
            [("a", "t", "pass")],
        ):
            self.assertTrue(checker.malformed_inventory(bad), bad)


class JobPrefixTest(unittest.TestCase):
    """The shard job names a run's receipts are looked up under."""

    def test_without_a_caller_prefix_today_s_names_hold(self):
        self.assertEqual(checker.job_prefix({"GITHUB_EVENT_NAME": "pull_request"}), "")
        self.assertEqual(checker.job_prefix({"GITHUB_EVENT_NAME": "push"}), "")
        self.assertEqual(
            checker.job_prefix({"GITHUB_EVENT_NAME": "merge_group"}), "backend / "
        )
        # The workflow passes the input even when nobody set it.
        self.assertEqual(
            checker.job_prefix(
                {"GITHUB_EVENT_NAME": "merge_group", "BACKEND_JOB_PREFIX": ""}
            ),
            "backend / ",
        )

    def test_a_caller_s_prefix_is_used_and_must_be_a_job_name(self):
        env = {"GITHUB_EVENT_NAME": "pull_request"}
        self.assertEqual(
            checker.job_prefix({**env, "BACKEND_JOB_PREFIX": "retarget-backend / "}),
            "retarget-backend / ",
        )
        for bad in ("retarget-backend", " / ", "a / b / ", "x/ ", "x\n / "):
            with self.subTest(prefix=bad), self.assertRaises(ValueError):
                checker.job_prefix({**env, "BACKEND_JOB_PREFIX": bad})


class ProducerIdentityTest(unittest.TestCase):
    def test_partial_rerun_needs_the_latest_success_for_each_leg(self):
        matrix = json.dumps(
            {
                "include": [
                    {"suite": "main", "name": "pytest", "group": n} for n in (1, 2)
                ]
            }
        )
        temp = self.enterContext(tempfile.TemporaryDirectory())
        env = {
            "RUNNER_TEMP": temp,
            "GITHUB_STEP_SUMMARY": str(pathlib.Path(temp) / "summary"),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_RUN_ID": "100",
            "GITHUB_REPOSITORY": "fixture/repo",
            "GITHUB_SHA": "c" * 40,
            # Not the runner's own attempt: these listings are attempt-less.
            "GITHUB_RUN_ATTEMPT": "",
            "SHARDS": matrix,
        }
        common = {
            "sha": env["GITHUB_SHA"],
            "run": "100",
            "suite": "main",
            "ee": "oss",
            "db": "schema",
            "durations": "0" * 64,
            "temporal": "1" * 64,
            "matrix": hashlib.sha256(matrix.encode()).hexdigest(),
        }
        # Each job ran on its own: distinct start and end times.
        jobs = [
            {
                "name": f"pytest shard {group}",
                "run_attempt": attempt,
                "conclusion": "success",
                "started_at": f"2026-11-22T10:0{group}:0{attempt}Z",
                "completed_at": f"2026-11-22T10:1{group}:0{attempt}Z",
            }
            for group, attempt in ((1, 1), (2, 1), (2, 2))
        ]
        artifacts = [
            {"name": f"collected-ids-main-{n}", "id": n, "digest": "sha256:fixture"}
            for n in (1, 2)
        ]
        receipts = [dict(common, group=n, attempt=n) for n in (1, 2)]
        rows = [
            [
                str(n),
                f"test_{n}",
                [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]],
            ]
            for n in (1, 2)
        ]

        def artifact(a, repo):
            n = a["id"]
            return (
                receipts[n - 1],
                [rows[n - 1]],
                "same-order",
                [r[:2] + ["pass"] for r in rows] if n == 1 else None,
            )

        with (
            patch.dict(os.environ, env),
            patch.object(
                checker,
                "pages",
                side_effect=lambda _, field: jobs if field == "jobs" else artifacts,
            ),
            patch.object(checker, "verify_artifact", side_effect=artifact),
            patch.object(checker, "run_date", return_value=datetime.date(2026, 11, 22)),
            # A producer the listings do not show is read again after a pause.
            patch.object(checker.time, "sleep") as slept,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            checker.verify_run()
            self.assertFalse(slept.called)  # Everything listed: no wait.

            # The listings show shard 2 only from their second read: it
            # qualifies after one pause. Shown nowhere, it fails closed by name.
            def lagging(reads):
                def pages(_, field):
                    reads.append(field)
                    if len(reads) > 2:
                        return jobs if field == "jobs" else artifacts
                    if field == "jobs":
                        return [j for j in jobs if j["name"] != "pytest shard 2"]
                    return artifacts[:1]

                return pages

            with patch.object(checker, "pages", side_effect=lagging([])):
                checker.verify_run()
            self.assertEqual([c.args[0] for c in slept.call_args_list], [5])
            slept.reset_mock()
            with (
                # The listings never show shard 2.
                patch.object(
                    checker,
                    "pages",
                    side_effect=lambda endpoint, field: (
                        [j for j in jobs if j["name"] != "pytest shard 2"]
                        if field == "jobs"
                        else artifacts[:1]
                    ),
                ),
                self.assertRaisesRegex(
                    ValueError,
                    "after 90 s of reading, the run's listings still do not show"
                    " job 'pytest shard 2', artifact collected-ids-main-2",
                ),
            ):
                checker.verify_run()
            self.assertEqual(
                [c.args[0] for c in slept.call_args_list], list(checker.SETTLE_PAUSES)
            )
            slept.reset_mock()
            with patch.dict(os.environ, GITHUB_EVENT_NAME="merge_group"):
                with self.assertRaisesRegex(ValueError, "missing producer"):
                    checker.verify_run()
                for job in jobs:
                    job["name"] = "backend / " + job["name"]
                checker.verify_run()
                for job in jobs:
                    job["name"] = job["name"].removeprefix("backend / ")
            for field, invalid in (
                ("attempt", 1),
                ("sha", "stale"),
                ("ee", "f" * 40),
                ("temporal", ""),
                ("matrix", "other"),
            ):
                with (
                    self.subTest(field=field),
                    patch.dict(receipts[1], {field: invalid}),
                    self.assertRaises(ValueError),
                ):
                    checker.verify_run()
            # Failure in the first leg must not discard or misattribute the
            # other producer's authenticated evidence, even in enforced mode.
            rows[1][2][1] = ["call", "runtime-skip", "missing service"]
            report = pathlib.Path(temp) / "backend-runtime-skips.json"
            for cause, change in (
                (
                    "unsuccessful producer for main/1",
                    patch.dict(jobs[0], conclusion="failure"),
                ),
                (
                    "unsuccessful producer for main/2",
                    patch.dict(jobs[-1], conclusion="failure"),
                ),
                ("shards disagree", patch.dict(receipts[0], ee="f" * 40)),
            ):
                with (
                    self.subTest(cause=cause),
                    change,
                    patch.dict(os.environ, BACKEND_ENFORCE_RUNTIME_SKIPS="true"),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    with self.assertRaisesRegex(ValueError, cause):
                        checker.verify_run()
                    evidence = json.loads(report.read_text())
                    self.assertTrue(evidence["partial"])
                    self.assertEqual(
                        [(s["id"], s["group"]) for s in evidence["tests"]], [("2", 2)]
                    )
                    self.assertIn(
                        "(partial evidence)::main/2 test_2: call: missing service",
                        output.getvalue(),
                    )
                    self.assertIn(
                        "Partial evidence only",
                        pathlib.Path(env["GITHUB_STEP_SUMMARY"]).read_text(),
                    )
            artifacts.pop()
            with self.assertRaises(ValueError):
                checker.verify_run()

    def test_planned_shards_share_the_plan_and_not_the_collection(self):
        matrix = json.dumps(
            {
                "include": [
                    {"suite": "main", "name": "pytest", "group": n} for n in (1, 2)
                ]
            }
        )
        temp = self.enterContext(tempfile.TemporaryDirectory())
        env = {
            "RUNNER_TEMP": temp,
            "GITHUB_STEP_SUMMARY": str(pathlib.Path(temp) / "summary"),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_RUN_ID": "100",
            "GITHUB_REPOSITORY": "fixture/repo",
            "GITHUB_SHA": "c" * 40,
            "GITHUB_RUN_ATTEMPT": "1",
            "SHARDS": matrix,
        }
        receipts = [
            {
                "sha": env["GITHUB_SHA"],
                "run": "100",
                "suite": "main",
                "group": n,
                "attempt": 1,
                "ee": "oss",
                "db": "schema",
                "durations": "0" * 64,
                "temporal": "1" * 64,
                "matrix": hashlib.sha256(matrix.encode()).hexdigest(),
                "selection": "files",
                "plan": "a" * 64,
            }
            for n in (1, 2)
        ]
        jobs = [
            {
                "name": f"pytest shard {n}",
                "run_attempt": 1,
                "conclusion": "success",
                "started_at": f"2026-11-22T10:0{n}:00Z",
                "completed_at": f"2026-11-22T10:1{n}:00Z",
            }
            for n in (1, 2)
        ]
        artifacts = [
            {"name": f"collected-ids-main-{n}", "id": n, "digest": "sha256:fixture"}
            for n in (1, 2)
        ]
        rows = [[str(n), f"test_{n}", PASSED] for n in (1, 2)]
        inventory = [[str(n), f"test_{n}", "pass"] for n in (1, 2)]

        def artifact(a, repo):
            n = a["id"]
            # Each planned shard collected its own share: different records.
            return (
                receipts[n - 1],
                [rows[n - 1]],
                f"share-{n}",
                inventory if n == 1 else None,
            )

        with (
            patch.dict(os.environ, env),
            patch.object(
                checker,
                "pages",
                side_effect=lambda _, field: jobs if field == "jobs" else artifacts,
            ),
            patch.object(checker, "verify_artifact", side_effect=artifact),
            patch.object(checker, "run_date", return_value=datetime.date(2026, 11, 22)),
            patch.object(checker, "read_runtime_skip_rules", return_value=[]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            checker.verify_run()
            for cause, change in (
                ("shards disagree", patch.dict(receipts[1], plan="b" * 64)),
                ("shards disagree", patch.dict(receipts[1], selection="pytest-split")),
                ("names no plan digest", patch.dict(receipts[1], plan="")),
                ("unknown leg selection", patch.dict(receipts[1], selection="some")),
            ):
                with (
                    self.subTest(cause=cause),
                    change,
                    self.assertRaisesRegex(ValueError, cause),
                ):
                    checker.verify_run()
            # Exactly once still holds across the shares: a test in both fails.
            rows[1][0], rows[1][1] = rows[0][0], rows[0][1]
            with self.assertRaisesRegex(ValueError, "unexpected, repeated"):
                checker.verify_run()

    def test_a_rerun_of_failed_jobs_qualifies_on_carried_over_receipts(self):
        # Attempt 2 re-ran shard 2 only. Shard 1 appears again as a copy (same
        # start and end, the new attempt number) and keeps its attempt 1 receipt.
        def job(group, attempt, start, conclusion="success"):
            return {
                "name": f"pytest shard {group}",
                "run_attempt": attempt,
                "conclusion": conclusion,
                "started_at": f"2026-11-22T10:{start}:00Z",
                "completed_at": f"2026-11-22T10:{start}:30Z",
            }

        carried = [job(1, 1, "01"), job(1, 2, "01")]
        rerun = [job(2, 1, "02", "failure"), job(2, 2, "20")]
        self.assertEqual(checker.producer_attempt(carried, "pytest shard 1")[1], 1)
        self.assertEqual(checker.producer_attempt(rerun, "pytest shard 2")[1], 2)
        self.assertEqual(
            checker.producer_attempt(rerun, "pytest shard 2")[0]["conclusion"],
            "success",
        )
        # Three attempts, the shard re-run in the second and copied into the third.
        self.assertEqual(
            checker.producer_attempt(
                [job(3, 1, "03", "failure"), job(3, 2, "30"), job(3, 3, "30")], "s"
            )[1],
            2,
        )
        for bad, cause in (
            ([], "missing producer"),
            ([{**job(1, 1, "01"), "completed_at": None}], "missing producer"),
            ([job(1, 1, "01"), job(1, 1, "01")], "repeated producer"),
            # A copy two attempts on with no copy between is not a re-run copy.
            ([job(1, 1, "01"), job(1, 3, "01")], "inconsistent producer copies"),
        ):
            with self.subTest(cause=cause), self.assertRaisesRegex(ValueError, cause):
                checker.producer_attempt(bad, "pytest shard 1")

    def test_failed_inventory_cannot_qualify_even_when_it_wrote_json(self):
        for status in (None, b"1\n", b"0\n"):
            with self.subTest(status=status):
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w") as archive:
                    archive.writestr("receipt.json", '{"group":1,"suite":"main"}')
                    archive.writestr("terminal.jsonl", "[]\n")
                    archive.writestr("collected-ids.txt", "some-id\n")
                    archive.writestr("eligible.json", "[]")
                    if status is not None:
                        archive.writestr("inventory-exit.txt", status)
                raw = stream.getvalue()
                artifact = {
                    "id": 1,
                    "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                }
                done = subprocess.CompletedProcess([], 0, stdout=raw, stderr=b"")
                with patch.object(checker.subprocess, "run", return_value=done):
                    if status == b"0\n":
                        self.assertEqual(
                            checker.verify_artifact(artifact, "repo")[3], []
                        )
                    else:
                        with self.assertRaises((ValueError, KeyError)):
                            checker.verify_artifact(artifact, "repo")

    def test_an_extra_services_receipt_changes_no_verdict(self):
        # service_receipt.py adds services.json to the same artifact. The
        # verifier reads named members only, so the result is identical.
        results = []
        for extra in (False, True):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("receipt.json", '{"group":1,"suite":"main"}')
                archive.writestr("terminal.jsonl", "[]\n")
                archive.writestr("collected-ids.txt", "some-id\n")
                archive.writestr("eligible.json", "[]")
                archive.writestr("inventory-exit.txt", b"0\n")
                if extra:
                    archive.writestr("services.json", '{"schema":1,"services":{}}\n')
            raw = stream.getvalue()
            artifact = {"id": 1, "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}
            done = subprocess.CompletedProcess([], 0, stdout=raw, stderr=b"")
            with patch.object(checker.subprocess, "run", return_value=done):
                results.append(checker.verify_artifact(artifact, "repo"))
        self.assertEqual(results[0], results[1])

    def test_raw_archive_digest_is_mandatory(self):
        wrong = subprocess.CompletedProcess([], 0, stdout=b"wrong bytes", stderr=b"")
        with (
            patch.object(checker.subprocess, "run", return_value=wrong) as ran,
            patch.object(checker.time, "sleep") as slept,
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(
                ValueError, "digest mismatch for artifact 1, after 14 tries in 300 s"
            ),
        ):
            checker.verify_artifact({"id": 1, "digest": "sha256:other"}, "fixture/repo")
        # A wrong digest is fetched again from scratch, in the one retry budget
        # (a sleep that does not sleep still ends it), before failing closed.
        self.assertEqual(
            [c.args[0] for c in slept.call_args_list], [2, 4, 8, 16] + [30] * 9
        )
        self.assertEqual(ran.call_count, 14)

    def test_a_full_rerun_reads_each_shard_s_artifact_from_its_attempt(self):
        """Run 45532046719, attempt 2 (a full re-run), listed
        collected-ids-metrics-11 twice: attempt 1's upload (02:54:44Z, inside
        02:19:38-02:54:51Z) and attempt 2's (03:20:38Z, inside
        02:57:55-03:20:43Z). Each leg qualifies on its own attempt's artifact
        and stays exactly-once within that attempt."""
        matrix = json.dumps(
            {
                "include": [
                    {"suite": "main", "name": "pytest", "group": n} for n in (1, 2)
                ]
            }
        )
        temp = self.enterContext(tempfile.TemporaryDirectory())
        env = {
            "RUNNER_TEMP": temp,
            "GITHUB_STEP_SUMMARY": str(pathlib.Path(temp) / "summary"),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_RUN_ID": "100",
            "GITHUB_REPOSITORY": "fixture/repo",
            "GITHUB_SHA": "c" * 40,
            "GITHUB_RUN_ATTEMPT": "2",
            "SHARDS": matrix,
        }
        common = {
            "sha": env["GITHUB_SHA"],
            "run": "100",
            "suite": "main",
            "ee": "oss",
            "db": "schema",
            "durations": "0" * 64,
            "temporal": "1" * 64,
            "matrix": hashlib.sha256(matrix.encode()).hexdigest(),
        }
        windows = {
            1: ("2026-11-25T02:19:38Z", "2026-11-25T02:54:51Z"),
            2: ("2026-11-25T02:57:55Z", "2026-11-25T03:20:43Z"),
        }
        jobs = [
            {
                "name": f"pytest shard {group}",
                "run_attempt": attempt,
                "conclusion": "success",
                "started_at": windows[attempt][0],
                "completed_at": windows[attempt][1],
            }
            for group in (1, 2)
            for attempt in (1, 2)
        ]
        # Shard 1 lists one artifact (attempt 2's); shard 2 lists both.
        artifacts = [
            {
                "name": "collected-ids-main-1",
                "id": 11,
                "digest": "sha256:fixture",
                "created_at": "2026-11-25T03:19:02Z",
            },
            {
                "name": "collected-ids-main-2",
                "id": 21,
                "digest": "sha256:fixture",
                "created_at": "2026-11-25T02:54:44Z",
            },
            {
                "name": "collected-ids-main-2",
                "id": 22,
                "digest": "sha256:fixture",
                "created_at": "2026-11-25T03:20:38Z",
            },
        ]
        receipts = {
            11: dict(common, group=1, attempt=2),
            21: dict(common, group=2, attempt=1),
            22: dict(common, group=2, attempt=2),
        }
        rows = {
            n: [
                str(n),
                f"test_{n}",
                [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]],
            ]
            for n in (1, 2)
        }
        downloaded = []

        def artifact(a, repo):
            downloaded.append(a["id"])
            group = receipts[a["id"]]["group"]
            return (
                receipts[a["id"]],
                [rows[group]],
                "same-order",
                [r[:2] + ["pass"] for r in rows.values()] if group == 1 else None,
            )

        listed = list(artifacts)
        with (
            patch.dict(os.environ, env),
            patch.object(
                checker,
                "pages",
                side_effect=lambda _, field: jobs if field == "jobs" else listed,
            ),
            patch.object(checker, "verify_artifact", side_effect=artifact),
            patch.object(checker, "run_date", return_value=datetime.date(2026, 11, 25)),
            patch.object(checker.time, "sleep") as slept,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            # Before this change: "the run does not have exactly one artifact
            # per planned shard".
            checker.verify_run()
            self.assertFalse(slept.called)
            self.assertEqual(sorted(downloaded), [11, 22])
            self.assertIn(
                "main/2: attempt 2, artifact 22 sha256:fixture", output.getvalue()
            )

            # Still exactly once within the attempt: a second artifact from
            # attempt 2's own window fails.
            listed = [*artifacts, dict(artifacts[2], id=23)]
            with self.assertRaisesRegex(
                ValueError,
                "main/2: 2 artifacts from the producing attempt 2, not exactly one",
            ):
                checker.verify_run()

            # Only attempt 1's artifact listed: the listings wait for attempt
            # 2's, then fail closed naming it; attempt 1's is never read.
            listed = [artifacts[0], artifacts[1], dict(artifacts[1], id=24)]
            downloaded.clear()
            with self.assertRaisesRegex(ValueError, "artifact collected-ids-main-2"):
                checker.verify_run()
            self.assertNotIn(21, downloaded)
            self.assertNotIn(24, downloaded)

            # One listed artifact is taken as the leg's (no clock comparison
            # can fail it), so a lone stale one is read: its receipt names
            # attempt 1, not the producing attempt 2, and the leg fails closed.
            listed = [artifacts[0], artifacts[1]]
            slept.reset_mock()
            with self.assertRaisesRegex(
                ValueError, "main/2: absent or superseded producer for main/2"
            ):
                checker.verify_run()
            self.assertFalse(slept.called)

    def test_an_artifact_belongs_to_the_job_that_ran_when_it_was_created(self):
        job = {
            "started_at": "2026-11-25T02:57:55Z",
            "completed_at": "2026-11-25T03:20:43Z",
        }
        listed = [
            {"id": 1, "created_at": "2026-11-25T02:54:44Z"},
            {"id": 2, "created_at": "2026-11-25T03:20:38Z"},
            {"id": 3, "created_at": "2026-11-25T03:20:45Z"},  # GitHub rounding
            {"id": 4, "created_at": "2026-11-25T03:21:00Z"},
            {"id": 5},
        ]
        self.assertEqual([a["id"] for a in checker.produced_by(listed, job)], [2, 3])
        self.assertEqual(
            checker.produced_by(listed, {"started_at": job["started_at"]}), []
        )
        # One listed artifact is the leg's whatever its time: its receipt must
        # still name the producing attempt.
        self.assertEqual(checker.shard_artifacts(listed[:1], job), listed[:1])
        self.assertEqual(checker.shard_artifacts([], job), [])


class ListingSettleTest(unittest.TestCase):
    """GitHub can list a run's jobs seconds behind the jobs themselves.

    Merge group run 45343675711 read its jobs between 07:30:08 and 07:30:17Z
    without "backend / metrics shard 4", which had finished at 07:30:04Z; a
    fresh read shows it. Two of that run's planned metrics legs, as listed.
    """

    LEGS = {
        f"collected-ids-metrics-{n}": {
            "suite": "metrics",
            "name": "metrics",
            "group": n,
        }
        for n in (3, 4)
    }
    PREFIX = "backend / "

    @staticmethod
    def job(n, attempt=1, finished=True, conclusion="success"):
        return {
            "name": f"backend / metrics shard {n}",
            "run_attempt": attempt,
            "started_at": "2026-11-24T07:20:00Z",
            "completed_at": "2026-11-24T07:30:04Z" if finished else None,
            "conclusion": conclusion if finished else None,
        }

    @staticmethod
    def artifact(n):
        return {"name": f"collected-ids-metrics-{n}", "id": n, "digest": "sha256:x"}

    def settle(self, *rounds, attempt=1):
        """listings() over these (jobs, artifacts) rounds, the last one repeating."""
        reads, pauses = [], []

        def pages(endpoint, field):
            jobs, artifacts = rounds[min(len(reads) // 2, len(rounds) - 1)]
            reads.append(field)
            return [dict(row) for row in (jobs if field == "jobs" else artifacts)]

        with (
            patch.object(checker, "pages", pages),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            jobs, artifacts, missing = checker.listings(
                "runs/1", self.LEGS, self.PREFIX, attempt, pause=pauses.append
            )
        return jobs, artifacts, missing, pauses, reads, out.getvalue()

    def test_the_jobs_listing_is_read_thirty_to_a_page(self):
        # GitHub answered per_page=100 with HTTP 502 on large runs while
        # per_page=30 returned every job, so every round asks for 30.
        endpoints = []

        def pages(endpoint, field):
            endpoints.append(endpoint)
            return []

        with (
            patch.object(checker, "pages", pages),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            checker.listings("runs/1", self.LEGS, self.PREFIX, 1, pause=[].append)
        self.assertEqual(checker.JOBS_PAGE_SIZE, 30)
        jobs = {endpoint for endpoint in endpoints if "/jobs?" in endpoint}
        self.assertEqual(jobs, {"runs/1/jobs?filter=all&per_page=30"})

    def test_a_run_listed_in_full_is_read_once_and_waits_for_nothing(self):
        full = ([self.job(3), self.job(4)], [self.artifact(3), self.artifact(4)])
        _, artifacts, missing, pauses, reads, out = self.settle(full)
        self.assertEqual(
            (missing, pauses, reads, out), ([], [], ["jobs", "artifacts"], "")
        )
        self.assertEqual(
            sorted(artifacts), ["collected-ids-metrics-3", "collected-ids-metrics-4"]
        )

    def test_a_producer_the_listings_lag_behind_is_read_again_in_full(self):
        lagging = ([self.job(3)], [self.artifact(3)])
        full = ([self.job(3), self.job(4)], [self.artifact(3), self.artifact(4)])
        jobs, artifacts, missing, pauses, reads, out = self.settle(
            lagging, lagging, full
        )
        self.assertEqual(missing, [])
        self.assertEqual(pauses, [5, 10])
        # Both listings, in full, on every read: nothing is kept between reads.
        self.assertEqual(reads, ["jobs", "artifacts"] * 3)
        self.assertEqual(jobs["backend / metrics shard 4"], [self.job(4)])
        self.assertEqual(artifacts["collected-ids-metrics-4"], [self.artifact(4)])
        self.assertIn(
            "do not show job 'backend / metrics shard 4', artifact"
            " collected-ids-metrics-4 yet; reading them again in 5 s",
            out,
        )

    def test_a_producer_never_listed_is_still_missing_after_the_pauses(self):
        lagging = ([self.job(3)], [self.artifact(3)])
        _, _, missing, pauses, reads, _ = self.settle(lagging)
        self.assertEqual(
            missing,
            ["job 'backend / metrics shard 4'", "artifact collected-ids-metrics-4"],
        )
        self.assertEqual(pauses, list(checker.SETTLE_PAUSES))
        self.assertEqual(sum(pauses), 90)
        self.assertEqual(len(reads), 2 * (len(checker.SETTLE_PAUSES) + 1))

    def test_only_a_finished_job_of_this_attempt_counts(self):
        artifacts = [self.artifact(3), self.artifact(4)]
        for jobs in (
            # Attempt 2 lists only attempt 1's job for shard 4 so far.
            [self.job(3, 2), self.job(4, 1)],
            # Or lists it, but not yet as finished.
            [self.job(3, 2), self.job(4, 1), self.job(4, 2, finished=False)],
        ):
            with self.subTest(jobs=jobs):
                missing = self.settle((jobs, artifacts), attempt=2)[2]
                self.assertEqual(missing, ["job 'backend / metrics shard 4'"])
        # A re-run attempt lists a finished copy of each job it did not re-run.
        copied = [self.job(3, 2), self.job(4, 1), self.job(4, 2)]
        self.assertEqual(self.settle((copied, artifacts), attempt=2)[2], [])
        # Outside Actions the attempt is unknown: the latest job counts.
        self.assertEqual(self.settle((copied, artifacts), attempt=None)[2], [])
        unfinished = [self.job(3), self.job(4, 1), self.job(4, 2, finished=False)]
        self.assertEqual(
            self.settle((unfinished, artifacts), attempt=None)[2],
            ["job 'backend / metrics shard 4'"],
        )

    def test_an_unsuccessful_producer_s_artifact_is_not_waited_for(self):
        # A shard that failed before its upload never lists an artifact, and
        # the verdict fails on it anyway: nothing to wait for.
        for conclusion in ("failure", "cancelled", "timed_out"):
            with self.subTest(conclusion=conclusion):
                jobs = [self.job(3), self.job(4, conclusion=conclusion)]
                _, _, missing, pauses, _, _ = self.settle((jobs, [self.artifact(3)]))
                self.assertEqual((missing, pauses), ([], []))
        # Its job not yet listed as finished: still waited for, with its artifact.
        jobs = [self.job(3), self.job(4, finished=False)]
        missing = self.settle((jobs, [self.artifact(3)]))[2]
        self.assertEqual(
            missing,
            ["job 'backend / metrics shard 4'", "artifact collected-ids-metrics-4"],
        )

    def test_another_attempt_s_artifact_of_the_same_name_is_not_this_one(self):
        def job(n, attempt, start, end):
            return dict(self.job(n, attempt), started_at=start, completed_at=end)

        jobs = [
            job(3, 2, "2026-11-25T02:57:55Z", "2026-11-25T03:20:43Z"),
            job(4, 2, "2026-11-25T02:57:55Z", "2026-11-25T03:20:43Z"),
        ]
        old = dict(self.artifact(4), id=40, created_at="2026-11-25T02:54:44Z")
        new = dict(self.artifact(4), id=41, created_at="2026-11-25T03:20:38Z")
        three = dict(self.artifact(3), created_at="2026-11-25T03:10:00Z")
        # Attempt 1's artifact and a second one listed, neither from attempt 2.
        stale = dict(old, id=42, created_at="2026-11-25T02:50:00Z")
        missing = self.settle((jobs, [three, old, stale]), attempt=2)[2]
        self.assertEqual(missing, ["artifact collected-ids-metrics-4"])
        lagging = (jobs, [three, old, stale])
        full = (jobs, [three, old, new])
        _, _, missing, pauses, _, _ = self.settle(lagging, full, attempt=2)
        self.assertEqual((missing, pauses), ([], [5]))

    def test_the_run_attempt_comes_from_actions(self):
        self.assertEqual(checker.run_attempt({"GITHUB_RUN_ATTEMPT": "3"}), 3)
        for environ in ({}, {"GITHUB_RUN_ATTEMPT": ""}, {"GITHUB_RUN_ATTEMPT": "0"}):
            with self.subTest(environ=environ):
                self.assertIsNone(checker.run_attempt(environ))
        self.assertIsNone(checker.run_attempt({"GITHUB_RUN_ATTEMPT": "x"}))


class FakeClock:
    """time.monotonic for gh_api: it moves only when paused or when a try runs."""

    def __init__(self, now=0.0):
        self.now = now
        self.pauses = []

    def __call__(self):
        return self.now

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


class GhApiRetryTest(unittest.TestCase):
    """Transient GitHub API failures, as in run 45334240608 and the 4 Dec 2026
    merge queue (HTTP 502 for minutes), are read again within a time budget."""

    CUT = b"unexpected end of JSON input"
    BAD_GATEWAY = (1, b"", b"gh: HTTP 502: Bad Gateway")
    HANG = "hang"
    # Every pause of one read whose tries all fail at once: 300 s in all.
    FULL = [2, 4, 8, 16] + [30] * 9

    def runner(self, *results, clock=None, took=0):
        """subprocess.run over these (code, stdout, stderr) results; HANG times
        out. Each try moves the clock by took seconds (by the timeout on HANG).
        A try past the results raises IndexError: the retries must have ended."""
        calls = []
        queue = list(results)

        def run(cmd, capture_output, timeout):
            calls.append(cmd)
            self.assertEqual((capture_output, timeout), (True, 60))
            result = queue.pop(0)
            if result == self.HANG:
                if clock:
                    clock.now += timeout
                raise subprocess.TimeoutExpired(cmd, timeout)
            if clock:
                clock.now += took
            code, out, err = result
            return subprocess.CompletedProcess(cmd, code, stdout=out, stderr=err)

        return run, calls

    def gh(self, run, clock, args=("x",)):
        """gh_api(args) under the fake clock: (its result, what it printed)."""
        with contextlib.redirect_stdout(io.StringIO()) as out:
            value = checker.gh_api(list(args), run=run, pause=clock.pause, clock=clock)
        return value, out.getvalue()

    def test_a_transient_failure_is_read_again_from_scratch(self):
        clock = FakeClock()
        run, calls = self.runner((1, b"", self.CUT), (0, b'[{"jobs": [1, 2]}]', b""))
        value, out = self.gh(run, clock, ["--paginate", "--slurp", "x"])
        self.assertEqual(value, [{"jobs": [1, 2]}])
        self.assertEqual(calls, [["gh", "api", "--paginate", "--slurp", "x"]] * 2)
        self.assertEqual(clock.pauses, [2])
        # Each retry is announced, naming the read, the error and the pause.
        self.assertEqual(
            out,
            "::warning title=GitHub API read retried::gh api --paginate --slurp x:"
            " unexpected end of JSON input; try 2 in 2 s\n",
        )

    def test_an_http2_stream_reset_is_read_again(self):
        reset = (
            b"gh api --paginate --slurp repos/o/r/actions/runs/1/jobs failed: "
            b"stream error: stream ID 1; CANCEL; received from peer"
        )
        clock = FakeClock()
        run, calls = self.runner((1, b"", reset), (0, b'[{"jobs": [1]}]', b""))
        self.assertEqual(self.gh(run, clock)[0], [{"jobs": [1]}])
        self.assertEqual(len(calls), 2)
        self.assertEqual(clock.pauses, [2])

    def test_gh_s_deadline_and_connection_errors_are_read_again(self):
        for error in (
            b'Get "https://api.github.com/x": context deadline exceeded',
            b"stream error: stream ID 5; INTERNAL_ERROR; received from peer",
            b"error connecting to api.github.com",
        ):
            with self.subTest(error=error):
                clock = FakeClock()
                run, calls = self.runner((1, b"", error), (0, b"[]", b""))
                self.assertEqual(self.gh(run, clock)[0], [])
                self.assertEqual((len(calls), clock.pauses), (2, [2]))

    def test_a_cut_short_body_is_never_used(self):
        clock = FakeClock()
        run, _ = self.runner((0, b'[{"jobs": [1,', b""), (0, b'[{"jobs": [1]}]', b""))
        self.assertEqual(self.gh(run, clock)[0], [{"jobs": [1]}])
        self.assertEqual(clock.pauses, [2])

    def test_other_failures_fail_at_once_with_gh_s_error(self):
        for error in (
            b"gh: Not Found (HTTP 404)",
            b"gh: Bad credentials (HTTP 401)",
            b"gh: Resource not accessible by integration (HTTP 403)",
        ):
            with self.subTest(error=error):
                clock = FakeClock()
                run, calls = self.runner((1, b"", error))
                with self.assertRaisesRegex(
                    subprocess.CalledProcessError, r"after 1 tries in 0 s: gh: "
                ):
                    self.gh(run, clock)
                self.assertEqual((len(calls), clock.pauses), (1, []))

    def test_a_5xx_streak_shorter_than_the_budget_succeeds(self):
        # The jobs listing answered HTTP 502 for minutes on 4 Dec 2026; four
        # tries (14 s) ejected the merge group. A 300 s streak is now read out.
        clock = FakeClock()
        run, calls = self.runner(*[self.BAD_GATEWAY] * 13, (0, b"[{}]", b""))
        value, out = self.gh(run, clock)
        self.assertEqual(value, [{}])
        self.assertEqual(len(calls), 14)
        self.assertEqual(clock.pauses, self.FULL)
        self.assertEqual(out.count("::warning title=GitHub API read retried::"), 13)
        self.assertIn("HTTP 502: Bad Gateway; try 14 in 30 s\n", out)

    def test_a_streak_longer_than_the_budget_fails_closed(self):
        for bad in (
            (1, b"", self.CUT),
            self.BAD_GATEWAY,
            (1, b"", b"stream error: stream ID 3; REFUSED_STREAM; received from peer"),
            (0, b"[{", b""),
        ):
            with self.subTest(bad=bad):
                clock = FakeClock()
                run, calls = self.runner(*[bad] * 14)
                with self.assertRaisesRegex(
                    (subprocess.CalledProcessError, ValueError),
                    r"after 14 tries in 300 s",
                ):
                    self.gh(run, clock)
                self.assertEqual(len(calls), 14)
                self.assertEqual(clock.pauses, self.FULL)

    def test_the_backoff_doubles_up_to_its_cap(self):
        self.assertEqual(
            [checker.api_backoff(n) for n in range(1, 10)],
            [2, 4, 8, 16, 30, 30, 30, 30, 30],
        )
        self.assertEqual(checker.API_BACKOFF_CAP_SECONDS, 30)
        self.assertEqual(sum(self.FULL), checker.API_RETRY_BUDGET_SECONDS)

    def test_slow_tries_count_against_the_budget(self):
        clock = FakeClock()
        bad = (1, b"", b"gh: HTTP 503: Service Unavailable")
        run, calls = self.runner(*[bad] * 5, clock=clock, took=50)
        with self.assertRaisesRegex(checker.GhApiError, "after 5 tries in 280 s"):
            self.gh(run, clock)
        self.assertEqual(clock.pauses, [2, 4, 8, 16])

    def test_a_hung_try_is_killed_and_read_again(self):
        clock = FakeClock()
        run, calls = self.runner(self.HANG, (0, b"[]", b""), clock=clock)
        self.assertEqual(self.gh(run, clock)[0], [])
        self.assertEqual(clock.pauses, [2])
        # Hung every time: it fails closed as a failed gh (exit 124, as
        # timeout(1) exits), which the verdict's handlers catch like any other.
        clock = FakeClock()
        run, calls = self.runner(*[self.HANG] * 5, clock=clock)
        with self.assertRaisesRegex(
            subprocess.CalledProcessError,
            r"after 5 tries in 330 s: no answer within 60 s",
        ) as caught:
            self.gh(run, clock)
        self.assertEqual(caught.exception.returncode, 124)
        self.assertEqual(clock.pauses, [2, 4, 8, 16])

    def test_the_verdict_s_cutoff_ends_every_read_s_retries(self):
        # Only the --terminal entry point sets the cutoff, from its own start.
        self.assertIsNone(checker.retry_deadline)
        source = (CI / "check_collected_ids.py").read_text(encoding="utf-8")
        self.assertIn(
            "        retry_deadline = time.monotonic() + API_RETRY_CUTOFF_SECONDS\n"
            "        verify_run()\n",
            source.split('if __name__ == "__main__":\n', 1)[1],
        )
        self.assertEqual(checker.API_RETRY_CUTOFF_SECONDS, 90 + 300 + 150)
        clock = FakeClock()
        run, calls = self.runner(*[self.BAD_GATEWAY] * 4)
        with (
            patch.object(checker, "retry_deadline", 20),
            self.assertRaisesRegex(checker.GhApiError, "after 4 tries in 14 s"),
        ):
            self.gh(run, clock)
        self.assertEqual(clock.pauses, [2, 4, 8])
        # Past the cutoff, a transient failure fails at once.
        clock = FakeClock(now=25)
        run, calls = self.runner(self.BAD_GATEWAY)
        with (
            patch.object(checker, "retry_deadline", 20),
            self.assertRaisesRegex(checker.GhApiError, "after 1 tries in 0 s"),
        ):
            self.gh(run, clock)
        self.assertEqual(clock.pauses, [])

    def test_the_qualification_job_outlasts_the_retry_cutoff(self):
        match = re.search(r"(?m)^  terminal-parity:\n((?:    .*\n|\n)*)", WORKFLOW)
        job = match.group(1)
        minutes = int(re.search(r"(?m)^    timeout-minutes: (\d+)$", job).group(1))
        self.assertEqual(minutes, 15)
        # The last pause ends by the cutoff, one try may then run its 60 s, the
        # downloads and checks after recovery take about 60 s and the job's
        # other steps about 60 s: 12 minutes, 3 short of the timeout.
        cutoff = checker.API_RETRY_CUTOFF_SECONDS
        worst = cutoff + checker.API_ATTEMPT_TIMEOUT_SECONDS + 60 + 60
        self.assertLessEqual(worst + 180, minutes * 60)

    def test_the_verdict_s_reads_go_through_the_retry(self):
        run, calls = self.runner(
            (1, b"", self.CUT),
            (0, b'[{"jobs": [{"name": "a"}]}, {"jobs": [{"name": "b"}]}]', b""),
            (0, b'{"created_at": "2026-11-24T05:00:00Z"}', b""),
        )
        with (
            patch.object(checker.subprocess, "run", run),
            patch.object(checker.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                [job["name"] for job in checker.pages("runs/1/jobs", "jobs")],
                ["a", "b"],
            )
            self.assertEqual(checker.run_date("runs/1"), datetime.date(2026, 11, 24))
        self.assertEqual(len(calls), 3)

    def test_a_download_cut_short_is_fetched_again_in_the_same_budget(self):
        good = b"whole archive"
        artifact = {"id": 7, "digest": "sha256:" + hashlib.sha256(good).hexdigest()}
        short = (0, b"whole arch", b"")
        clock = FakeClock()
        run, calls = self.runner(short, self.BAD_GATEWAY, (0, good, b""))
        with contextlib.redirect_stdout(io.StringIO()):
            raw = checker.download_artifact(
                artifact, "repo", run=run, pause=clock.pause, clock=clock
            )
        self.assertEqual(raw, good)
        self.assertEqual(
            calls, [["gh", "api", "repos/repo/actions/artifacts/7/zip"]] * 3
        )
        self.assertEqual(clock.pauses, [2, 4])
        # One budget for mismatches and failures alike, never a loop in a loop.
        clock = FakeClock()
        run, calls = self.runner(*[short, self.BAD_GATEWAY] * 7)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(
                subprocess.CalledProcessError, "after 14 tries in 300 s"
            ),
        ):
            checker.download_artifact(
                artifact, "repo", run=run, pause=clock.pause, clock=clock
            )
        self.assertEqual((len(calls), clock.pauses), (14, self.FULL))


class TimeoutOverridesFileTest(unittest.TestCase):
    """The shard's per-test limit overrides name real tests with sane limits."""

    def test_every_listed_test_exists_and_its_limit_is_bounded(self):
        overrides = json.loads(
            (CI / "test_timeout_overrides.json").read_text(encoding="utf-8")
        )
        self.assertIsInstance(overrides, dict)
        self.assertTrue(overrides)
        for nodeid, seconds in overrides.items():
            with self.subTest(nodeid=nodeid):
                path, _, name = nodeid.partition("::")
                source = ROOT / "futureagi" / path
                self.assertTrue(source.is_file(), path)
                function = name.split("[", 1)[0].rsplit("::", 1)[-1]
                self.assertIn(f"def {function}(", source.read_text(encoding="utf-8"))
                # Above the 600 s default, and short enough to fire before the
                # 45-minute main shard job is cancelled.
                self.assertGreater(seconds, 600)
                self.assertLessEqual(seconds, 1500)


@unittest.skipUnless(plugin, "run with the shard pytest installation")
class PluginProtocolTest(unittest.TestCase):
    def pytest_run(self, root, *args, env=None, check=True, timeout=None):
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "collected_ids", *args],
            cwd=root,
            env={
                **os.environ,
                "PYTHONPATH": str(CI),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTEST_ADDOPTS": "",
                **(env or {}),
            },
            check=check,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    @unittest.skipUnless(
        (CI.parent / "ee/tests/agentic_eval").is_dir(), "EE suite absent"
    )
    def test_agentic_marker_only_selects_tests_in_its_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            suite = root / "agentic_eval"
            suite.mkdir()
            shutil.copyfile(
                CI.parent / "ee/tests/agentic_eval/conftest.py", suite / "conftest.py"
            )
            for path in (suite / "test_inside.py", root / "test_outside.py"):
                path.write_text("def test_example(): pass")
            for marker, selected in (
                ("agentic_eval", "agentic_eval/test_inside.py"),
                ("not metrics and not agentic_eval", "test_outside.py"),
            ):
                result = self.pytest_run(root, "--collect-only", "-m", marker)
                nodes = [
                    line
                    for line in result.stdout.splitlines()
                    if "::test_example" in line
                ]
                self.assertEqual(nodes, [f"{selected}::test_example"])

    @unittest.skipUnless(
        (CI.parent / "ee/tests/agentic_eval").is_dir(), "EE suite absent"
    )
    def test_agentic_live_tests_are_marked_live_llm(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            suite = root / "agentic_eval"
            suite.mkdir()
            shutil.copyfile(
                CI.parent / "ee/tests/agentic_eval/conftest.py", suite / "conftest.py"
            )
            (suite / "test_probe.py").write_text(
                "def test_example(): pass\n\ndef test_live_provider_call(): pass\n"
            )
            for marker, selected in (
                ("(not live_llm) and agentic_eval", "test_example"),
                ("live_llm", "test_live_provider_call"),
            ):
                result = self.pytest_run(root, "--collect-only", "-m", marker)
                nodes = [
                    line
                    for line in result.stdout.splitlines()
                    if "test_probe.py::" in line
                ]
                self.assertEqual(nodes, [f"agentic_eval/test_probe.py::{selected}"])

    def test_each_leg_collects_only_its_planned_files_and_the_shares_partition(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            imports = root / "imports"
            imports.mkdir()
            # Each module notes which process imported it: a file another leg
            # owns must not even be imported (that is the time saved).
            probe = (
                "import os, pathlib\n"
                "pathlib.Path(os.environ['IMPORTS'], __name__.rsplit('.', 1)[-1]"
                " + '-' + os.environ['LEG']).touch()\n"
            )
            bodies = {
                "test_a.py": "def test_one(): pass\ndef test_two(): pass\n",
                "test_b.py": "def test_three(): pass\n",
                "test_c.py": (
                    "import pytest\n"
                    "@pytest.mark.parametrize('n', [1, 2, 3])\n"
                    "def test_four(n): pass\n"
                ),
                "sub/test_d.py": "def test_five(): pass\n",
                "test_ignored.py": "def test_never(): pass\n",
            }
            for name, body in bodies.items():
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text(probe + body)
            # pytest's own ignore rules still apply to a file the plan lists.
            (root / "conftest.py").write_text('collect_ignore = ["test_ignored.py"]\n')
            shard_plan = plugin.shard_plan
            plan = {
                "schema": 1,
                "suites": {
                    "main": {
                        "splits": 2,
                        "files": {"test_a.py": 1, "test_b.py": 2, "test_ignored.py": 1},
                        "split": {
                            "test_c.py": {
                                "home": 1,
                                "legs": [1, 2],
                                "items": {key("test_c.py::test_four[2]")[:24]: 2},
                            }
                        },
                    }
                },
            }
            plan_path = root / "shard-plan.json"
            plan_path.write_text(shard_plan.serialize(plan))
            unlisted = shard_plan.fallback_leg("sub/test_d.py", 2)

            def lines(path):
                return path.read_text().splitlines()

            full = root / "full.txt"
            self.pytest_run(
                root,
                "--collect-only",
                f"--ci-collected-ids={full}",
                env={"IMPORTS": str(imports), "LEG": "full"},
            )
            self.assertEqual(
                sorted(line.partition(" ")[2] for line in lines(full)),
                [
                    "sub/test_d.py::test_five",
                    "test_a.py::test_one",
                    "test_a.py::test_two",
                    "test_b.py::test_three",
                    "test_c.py::test_four[1]",
                    "test_c.py::test_four[2]",
                    "test_c.py::test_four[3]",
                ],
            )
            run = root / "run"
            directories = []
            shares = {}
            for group in (1, 2):
                directory = run / f"collected-ids-main-{group}"
                directory.mkdir(parents=True)
                self.pytest_run(
                    root,
                    f"--ci-shard-plan={plan_path}",
                    "--ci-shard-suite=main",
                    f"--ci-shard-group={group}",
                    "--ci-shard-splits=2",
                    f"--ci-collected-ids={directory / 'collected-ids.txt'}",
                    f"--ci-terminal-ids={directory / 'terminal.jsonl'}",
                    env={"IMPORTS": str(imports), "LEG": str(group)},
                )
                shares[group] = [
                    line.partition(" ")[2]
                    for line in lines(directory / "collected-ids.txt")
                ]
                ran = [
                    json.loads(line)[1] for line in lines(directory / "terminal.jsonl")
                ]
                self.assertEqual(sorted(ran), sorted(shares[group]))
                shutil.copyfile(plan_path, directory / "shard-plan.json")
                (directory / "receipt.json").write_text(
                    json.dumps(
                        {
                            "suite": "main",
                            "group": group,
                            "selection": "files",
                            "plan": hashlib.sha256(plan_path.read_bytes()).hexdigest(),
                        }
                    )
                )
                if group == 1:
                    shutil.copyfile(full, directory / "inventory-ids.txt")
                    (directory / "inventory-exit.txt").write_text("0\n")
                directories.append(str(directory))
            five = ["sub/test_d.py::test_five"]
            self.assertEqual(
                sorted(shares[1]),
                sorted(
                    [
                        "test_a.py::test_one",
                        "test_a.py::test_two",
                        "test_c.py::test_four[1]",
                        "test_c.py::test_four[3]",
                    ]
                    + (five if unlisted == 1 else [])
                ),
            )
            self.assertEqual(
                sorted(shares[2]),
                sorted(
                    ["test_b.py::test_three", "test_c.py::test_four[2]"]
                    + (five if unlisted == 2 else [])
                ),
            )
            self.assertEqual(
                sorted(path.name for path in imports.iterdir()),
                sorted(
                    [
                        "test_a-1",
                        "test_a-full",
                        "test_b-2",
                        "test_b-full",
                        "test_c-1",
                        "test_c-2",
                        "test_c-full",
                        f"test_d-{unlisted}",
                        "test_d-full",
                    ]
                ),
            )
            # The collection job's verdict on these real records.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = checker.main(["check", "--legs", "2", *directories])
            self.assertEqual(code, 0, out.getvalue())
            self.assertIn("each suite's 7 collected tests", out.getvalue())

    @unittest.skipUnless(
        importlib.util.find_spec("pytest_split"), "needs the shard pytest-split"
    )
    def test_a_planned_leg_still_stores_durations_on_dev_pushes(self):
        # Dev pushes pass --store-durations whichever way a leg chose its
        # tests; pytest-split must write the times without --splits.
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_a.py").write_text("def test_one(): pass\n")
            (root / "test_b.py").write_text("def test_two(): pass\n")
            plan_path = root / "shard-plan.json"
            plan_path.write_text(
                plugin.shard_plan.serialize(
                    {
                        "schema": 1,
                        "suites": {
                            "main": {
                                "splits": 2,
                                "files": {"test_a.py": 1, "test_b.py": 2},
                                "split": {},
                            }
                        },
                    }
                )
            )
            durations = root / ".test_durations"
            durations.write_text('{"test_b.py::test_two": 4.0}\n')
            self.pytest_run(
                root,
                "-p",
                "pytest_split.plugin",
                f"--ci-shard-plan={plan_path}",
                "--ci-shard-suite=main",
                "--ci-shard-group=1",
                "--ci-shard-splits=2",
                f"--durations-path={durations}",
                "--store-durations",
                timeout=60,
            )
            stored = json.loads(durations.read_text())
            self.assertEqual(
                set(stored), {"test_a.py::test_one", "test_b.py::test_two"}
            )
            self.assertEqual(stored["test_b.py::test_two"], 4.0)

    def test_a_shard_plan_that_does_not_fit_the_leg_stops_the_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_a.py").write_text("def test_one(): pass\n")
            plan_path = root / "shard-plan.json"
            plan_path.write_text(
                plugin.shard_plan.serialize(
                    {
                        "schema": 1,
                        "suites": {"main": {"splits": 2, "files": {}, "split": {}}},
                    }
                )
            )
            leg = [
                f"--ci-shard-plan={plan_path}",
                "--ci-shard-suite=main",
                "--ci-shard-group=1",
                "--ci-shard-splits=2",
            ]
            for args, message in (
                (leg[:1], "go together"),
                (leg[:3] + ["--ci-shard-splits=3"], "2 legs for main, the matrix 3"),
                (leg[:2] + ["--ci-shard-group=3"] + leg[3:], "is not 1..2"),
                (
                    leg[:1] + ["--ci-shard-suite=metrics"] + leg[2:],
                    "no suite 'metrics'",
                ),
            ):
                with self.subTest(message=message):
                    result = self.pytest_run(root, *args, check=False, timeout=60)
                    self.assertEqual(
                        result.returncode, 4, result.stdout + result.stderr
                    )
                    self.assertIn(message, result.stdout + result.stderr)
            plan_path.write_text('{"schema": 1, "suites": {"main": {"splits": 0}}}')
            result = self.pytest_run(root, *leg, check=False, timeout=60)
            self.assertEqual(result.returncode, 4, result.stdout + result.stderr)

    def test_a_test_that_hangs_is_ended_with_a_stack_dump(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_hang.py").write_text(
                "import time\n\ndef test_hang():\n    time.sleep(30)\n"
            )
            dump = root / "hang.txt"
            started = time.monotonic()
            result = self.pytest_run(
                root,
                "--ci-test-timeout=1",
                f"--ci-hang-dump={dump}",
                check=False,
                timeout=25,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertLess(time.monotonic() - started, 25)
            text = dump.read_text()
            self.assertIn("armed test_hang.py::test_hang\n", text)
            self.assertRegex(text, r"Thread 0x[0-9a-f]+ \(most recent call first\)")
            self.assertIn("test_hang", text.split("armed", 1)[1].split("Thread", 1)[1])

    def test_a_fast_test_passes_and_leaves_only_armed_lines(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_fast.py").write_text(
                "def test_one(): pass\n\ndef test_two(): pass\n"
            )
            dump = root / "hang.txt"
            self.pytest_run(
                root, "--ci-test-timeout=60", f"--ci-hang-dump={dump}", timeout=60
            )
            self.assertEqual(
                dump.read_text().splitlines(),
                ["armed test_fast.py::test_one", "armed test_fast.py::test_two"],
            )

    def test_a_failed_test_whose_teardown_hangs_is_still_ended(self):
        # pytest's faulthandler plugin cancels the timer when a call fails;
        # the watchdog must re-arm it so the teardown cannot run unbounded.
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_fail_then_hang.py").write_text(
                "import time\n"
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def slow_teardown():\n"
                "    yield\n"
                "    time.sleep(30)\n\n"
                "def test_fails(slow_teardown):\n"
                "    assert False\n"
            )
            dump = root / "hang.txt"
            started = time.monotonic()
            result = self.pytest_run(
                root,
                "--ci-test-timeout=2",
                f"--ci-hang-dump={dump}",
                check=False,
                timeout=25,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertLess(time.monotonic() - started, 20)
            text = dump.read_text()
            self.assertIn("armed test_fail_then_hang.py::test_fails\n", text)
            self.assertIn("Timeout (0:00:0", text)
            self.assertIn("slow_teardown", text)

    def test_a_listed_test_gets_its_own_longer_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_slow.py").write_text(
                "import time\n\ndef test_slow():\n    time.sleep(2)\n"
            )
            overrides = root / "overrides.json"
            overrides.write_text('{"test_slow.py::test_slow": 30}')
            dump = root / "hang.txt"
            self.pytest_run(
                root,
                "--ci-test-timeout=1",
                f"--ci-test-timeout-overrides={overrides}",
                f"--ci-hang-dump={dump}",
                timeout=60,
            )
            self.assertEqual(
                dump.read_text().splitlines(),
                ["armed test_slow.py::test_slow limit=30s"],
            )

    def test_an_unlisted_test_keeps_the_default_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_hang.py").write_text(
                "import time\n\ndef test_hang():\n    time.sleep(30)\n"
            )
            overrides = root / "overrides.json"
            overrides.write_text('{"test_hang.py::test_other": 60}')
            dump = root / "hang.txt"
            result = self.pytest_run(
                root,
                "--ci-test-timeout=1",
                f"--ci-test-timeout-overrides={overrides}",
                f"--ci-hang-dump={dump}",
                check=False,
                timeout=25,
            )
            self.assertNotEqual(result.returncode, 0)
            text = dump.read_text()
            self.assertIn("armed test_hang.py::test_hang\n", text)
            self.assertIn("Timeout (0:00:01)!", text)

    def test_a_malformed_overrides_file_stops_the_run(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_fast.py").write_text("def test_one(): pass\n")
            for content, message in (
                ('["x"]', "expected an object of test id -> seconds"),
                ('{"test_fast.py::test_one": 0}', "needs a positive number"),
                ('{"test_fast.py::test_one": "60"}', "needs a positive number"),
                ('{"test_fast.py::test_one": true}', "needs a positive number"),
            ):
                with self.subTest(content=content):
                    overrides = root / "overrides.json"
                    overrides.write_text(content)
                    result = self.pytest_run(
                        root,
                        "--ci-test-timeout=60",
                        f"--ci-test-timeout-overrides={overrides}",
                        check=False,
                        timeout=60,
                    )
                    # The loader's own usage error, not an unknown option.
                    self.assertEqual(result.returncode, 4)
                    self.assertIn(message, result.stderr + result.stdout)
                    self.assertNotIn("unrecognized arguments", result.stderr)

    def test_without_a_timeout_no_watchdog_is_registered(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_off.py").write_text(
                "def test_off(request):\n"
                "    plugins = request.config.pluginmanager.get_plugins()\n"
                "    names = [type(p).__name__ for p in plugins]\n"
                "    assert 'HangWatchdog' not in names\n"
            )
            dump = root / "hang.txt"
            self.pytest_run(root, f"--ci-hang-dump={dump}", timeout=60)
            self.assertFalse(dump.exists())

    def test_full_nodeids_are_opt_in_for_collection_and_terminal_receipts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            param_id = "long" * 100 + "tail"
            (root / "test_case.py").write_text(
                "import pytest\n"
                f"@pytest.mark.parametrize('value', [1], ids=[{param_id!r}])\n"
                "def test_case(value): assert value == 1\n"
            )
            nodeid = f"test_case.py::test_case[{param_id}]"
            digest = hashlib.sha256(nodeid.encode()).hexdigest()
            for full in (False, True):
                with self.subTest(full=full):
                    collected = root / "collected.txt"
                    terminal = root / "terminal.jsonl"
                    terminal.write_text("")
                    options = ["--ci-full-nodeids"] if full else []
                    self.pytest_run(
                        root,
                        f"--ci-collected-ids={collected}",
                        f"--ci-terminal-ids={terminal}",
                        *options,
                    )
                    display = nodeid if full else nodeid[: plugin.SHOWN_ID_LENGTH]
                    self.assertEqual(
                        collected.read_text(), f"{digest[:24]} {display}\n"
                    )
                    self.assertEqual(
                        json.loads(terminal.read_text())[:2], [digest, display]
                    )

    def test_runtime_skip_differs_from_a_declared_skip_in_real_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_outcome.py").write_text(
                textwrap.dedent("""\
                    import pytest
                    import unittest

                    @pytest.mark.skip(reason="declared")
                    def test_declared(): pass

                    def test_runtime(): pytest.skip("missing service")

                    @pytest.fixture
                    def engine():
                        # Pytest reports fixture skips at the item location too.
                        pytest.importorskip("module_that_is_missing_service")

                    def test_fixture_runtime(engine): pass

                    @pytest.mark.skipif(False, reason="never")
                    def test_false_condition(): pass

                    class Cases(unittest.TestCase):
                        def test_ran(self):
                            for value in (1, 2):
                                with self.subTest(value=value):
                                    self.assertGreater(value, 0)

                        def test_subskip(self):
                            with self.subTest():
                                self.skipTest("missing service")
                    """)
            )
            inventory = root / "expected.json"
            receipt = root / "terminal.jsonl"
            # Simulate a self-test running inside the main shard. None of its
            # pytest subprocesses may write to any inherited receipt path.
            outer = root / "outer-receipt"
            outer.write_text("outer")
            inherited = dict.fromkeys(
                ("COLLECTED_IDS_FILE", "TERMINAL_IDS_FILE", "ELIGIBLE_IDS_FILE"),
                str(outer),
            )
            self.pytest_run(
                root, "--collect-only", f"--ci-eligible-ids={inventory}", env=inherited
            )
            self.pytest_run(root, f"--ci-terminal-ids={receipt}", env=inherited)
            self.assertEqual(outer.read_text(), "outer")
            rows = [json.loads(line) for line in receipt.read_text().splitlines()]
            expected = json.loads(inventory.read_text())
            self.assertEqual(len(expected), 6)
            checker.check_terminals(expected, rows)
            skips = checker.runtime_skips(rows)
            self.assertEqual(
                {row["test"].split("::")[-1] for row in skips},
                {"test_runtime", "test_fixture_runtime", "test_subskip"},
            )
            for row in skips:
                self.assertIn("missing", str(row["skips"]))

    def test_only_the_excluded_examples_may_take_their_declared_collection_skip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_other.py").write_text("def test_other(): pass")
            # Use only the import-time guard, never the live LLM examples.
            example = root / "ee/experiments/src/agent/test_flow.py"
            example.parent.mkdir(parents=True)
            example.write_text(
                "import pytest\n"
                "pytestmark = [pytest.mark.external, pytest.mark.live_llm]\n"
                "pytest.skip('Experimental live LLM example; set RUN_EXPERIMENT_EXAMPLES=1 to run.', allow_module_level=True)\n"
            )
            inventory = root / "expected.json"

            def collect(markers):
                inventory.unlink(missing_ok=True)
                return self.pytest_run(
                    root,
                    "--collect-only",
                    "-m",
                    markers,
                    f"--ci-eligible-ids={inventory}",
                    env={"RUN_EXPERIMENT_EXAMPLES": "0"},
                    check=False,
                )

            result = collect("not live_llm")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                [r[1] for r in json.loads(inventory.read_text())],
                ["test_other.py::test_other"],
            )

            def rejected(markers):
                result = collect(markers)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(
                    "unexpected collection skip:", result.stdout + result.stderr
                )
                self.assertFalse(inventory.exists())

            rejected("live_llm")
            shutil.copyfile(example, root / "test_unrelated.py")
            rejected("not live_llm")
            (root / "test_unrelated.py").unlink()
            # Same path and opt-out reason, but -m now selects the module.
            example.write_text(
                example.read_text().replace(", pytest.mark.live_llm", "")
            )
            rejected("not live_llm")
            example.write_text(
                "import pytest\npytest.skip('missing service', allow_module_level=True)\n"
            )
            rejected("not live_llm")


class WorkflowTest(unittest.TestCase):
    def test_agentic_eval_is_a_disjoint_suite(self):
        self.assertIn("not metrics and not agentic_eval", WORKFLOW)
        self.assertIn('legs agentic_eval "agentic eval" agentic_eval', WORKFLOW)
        self.assertIn("AGENTIC_EVAL_SPLITS", WORKFLOW)

    def test_every_shard_records_its_collection(self):
        shard = WORKFLOW.split("      - name: Run shard\n", 1)[1].split(
            "  saml-multiworker:\n", 1
        )[0]
        self.assertIn("          PYTHONPATH: .ci\n", shard)
        self.assertIn(
            '--ci-collected-ids="$RUNNER_TEMP/shard-receipt/collected-ids.txt"', shard
        )
        self.assertIn(
            '--ci-terminal-ids="$RUNNER_TEMP/shard-receipt/terminal.jsonl"', shard
        )
        inventory = WORKFLOW.split(
            "      - name: Collect the eligible inventory without sharding\n", 1
        )[1].split("      - name:", 1)[0]
        self.assertIn(
            '--ci-eligible-ids="$RUNNER_TEMP/shard-receipt/eligible.json"', inventory
        )
        self.assertIn(" -p collected_ids ", shard)
        # A hung test ends the process with its stacks in the uploaded receipt.
        self.assertIn(
            "--ci-test-timeout=${{ matrix.suite == 'metrics' && 1500 || 600 }}", shard
        )
        self.assertIn(
            "--ci-test-timeout-overrides=.ci/test_timeout_overrides.json", shard
        )
        self.assertIn(
            '--ci-hang-dump="$RUNNER_TEMP/shard-receipt/hang-traceback.txt"', shard
        )
        self.assertIn(
            "          name: collected-ids-${{ matrix.suite }}-${{ matrix.group }}\n",
            shard,
        )
        # Shard 1 records the unsharded collection the planned shares must
        # partition, and every shard says how it chose its tests.
        self.assertIn(
            '--ci-collected-ids="$RUNNER_TEMP/shard-receipt/inventory-ids.txt"',
            inventory,
        )
        self.assertIn('--arg selection "$selection" --arg plan "$plan_sha"', shard)
        self.assertIn('cp "$plan" "$RUNNER_TEMP/shard-receipt/shard-plan.json"', shard)

    @staticmethod
    def selection_script():
        """Run shard's choice between the shard plan and the whole suite."""
        shard = WORKFLOW.split("      - name: Run shard\n", 1)[1]
        start = '          plan="$RUNNER_TEMP/shard-plan/shard-plan.json"\n'
        body = shard.split(start, 1)[1].split("          jq -nc ", 1)[0]
        return textwrap.dedent(start + body)

    def test_each_shard_collects_its_planned_files_or_the_whole_suite(self):
        shard = WORKFLOW.split("      - name: Run shard\n", 1)[1].split(
            "      - name:", 1
        )[0]
        self.assertIn('            "${select[@]}" \\\n', shard)
        self.assertIn("SHARD_PLAN_SHA256: ${{ needs.plan.outputs.shard_plan }}", shard)
        self.assertNotIn("--splitting-algorithm least_duration \\\n", shard)
        test = WORKFLOW.split("  test:\n", 1)[1].split("\n  saml-multiworker:", 1)[0]
        fetch = test.split("      - name: Fetch this run's shard plan\n", 1)[1].split(
            "\n      - ", 1
        )[0]
        self.assertIn("if: needs.plan.outputs.shard_plan != ''", fetch)
        self.assertIn("name: shard-plan", fetch)
        self.assertIn("path: ${{ runner.temp }}/shard-plan", fetch)
        # A published plan the leg does not have fails the leg before any
        # test, never silently: a leg alone on pytest-split could never pass
        # the collection check, and a re-run of the failed leg can.
        self.assertNotIn("continue-on-error", fetch)
        require = test.split("      - name: Require this run's shard plan\n", 1)[
            1
        ].split("\n      - ", 1)[0]
        self.assertIn("if: needs.plan.outputs.shard_plan != ''", require)
        self.assertNotIn("continue-on-error", require)
        self.assertIn(
            "SHARD_PLAN_SHA256: ${{ needs.plan.outputs.shard_plan }}", require
        )
        self.assertIn('echo "::error title=Shard plan::', require)
        self.assertIn("exit 1", require)
        order = [
            test.index("- name: Fetch this run's shard plan\n"),
            test.index("- name: Require this run's shard plan\n"),
            test.index("- name: Collect the eligible inventory without sharding\n"),
            test.index("- name: Run shard\n"),
        ]
        self.assertEqual(order, sorted(order))

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_the_require_step_fails_without_the_published_plan(self):
        test = WORKFLOW.split("  test:\n", 1)[1].split("\n  saml-multiworker:", 1)[0]
        require = test.split("      - name: Require this run's shard plan\n", 1)[
            1
        ].split("\n      - ", 1)[0]
        script = textwrap.dedent(require.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as temp:
            plans = pathlib.Path(temp) / "shard-plan"
            plans.mkdir()
            plan = plans / "shard-plan.json"
            plan.write_text('{"schema":1}\n')
            digest = hashlib.sha256(plan.read_bytes()).hexdigest()

            def run(sha):
                return subprocess.run(
                    ["bash", "-e", "-c", script],
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "RUNNER_TEMP": temp,
                        "SHARD_PLAN_SHA256": sha,
                    },
                    capture_output=True,
                    text=True,
                )

            self.assertEqual(run(digest).returncode, 0)
            for sha in ("0" * 64, digest[:63]):
                with self.subTest(sha=sha):
                    result = run(sha)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("::error title=Shard plan::", result.stdout)
            plan.unlink()
            result = run(digest)
            self.assertEqual(result.returncode, 1)
            self.assertIn("::error title=Shard plan::", result.stdout)

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_no_published_plan_falls_back_and_a_missing_one_fails_the_leg(self):
        script = self.selection_script() + (
            'printf "%s\\n" "$selection" "$plan_sha" "${select[@]}"\n'
        )
        with tempfile.TemporaryDirectory() as temp:
            plans = pathlib.Path(temp) / "shard-plan"
            plans.mkdir()
            (pathlib.Path(temp) / "shard-receipt").mkdir()
            plan = plans / "shard-plan.json"
            plan.write_text('{"schema":1}\n')
            digest = hashlib.sha256(plan.read_bytes()).hexdigest()
            whole = [
                "pytest-split",
                "",
                "--splits",
                "20",
                "--group",
                "3",
                "--splitting-algorithm",
                "least_duration",
            ]

            def run(sha, present=True):
                if not present:
                    plan.unlink(missing_ok=True)
                return subprocess.run(
                    ["bash", "-c", "set -euo pipefail\n" + script],
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "RUNNER_TEMP": temp,
                        "SHARD_PLAN_SHA256": sha,
                        "SUITE": "metrics",
                        "GROUP": "3",
                        "SUITE_SPLITS": "20",
                    },
                    capture_output=True,
                    text=True,
                )

            def chosen(sha, present=True):
                result = run(sha, present)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout.splitlines()

            self.assertEqual(
                chosen(digest),
                [
                    "files",
                    digest,
                    f"--ci-shard-plan={plan}",
                    "--ci-shard-suite=metrics",
                    "--ci-shard-group=3",
                    "--ci-shard-splits=20",
                ],
            )
            # The leg's artifact carries the plan it used.
            self.assertEqual(
                (pathlib.Path(temp) / "shard-receipt/shard-plan.json").read_bytes(),
                plan.read_bytes(),
            )
            # The plan job published no plan: every leg falls back alike. Said,
            # then the original selection: pytest-split's group.
            lines = chosen("", True)
            self.assertTrue(lines[0].startswith("::warning title=Shard plan::"), lines)
            self.assertEqual(lines[-8:], whole)
            # A published plan this leg lacks or holds altered fails the leg
            # before pytest: alone on pytest-split it could never pass the
            # collection check, and a re-run of this leg can.
            for sha, present in (
                ("0" * 64, True),
                (digest[:63], True),
                (digest + "\n", True),
                (digest, False),
            ):
                with self.subTest(sha=sha, present=present):
                    result = run(sha, present)
                    self.assertEqual(result.returncode, 1)
                    self.assertTrue(
                        result.stdout.startswith("::error title=Shard plan::"),
                        result.stdout,
                    )
                    self.assertNotIn("--splits", result.stdout)
                    self.assertNotIn("--ci-shard-plan", result.stdout)

    def test_the_plan_job_publishes_one_plan_from_the_floored_timings(self):
        plan = WORKFLOW.split("  plan:\n", 1)[1].split("\n  test:\n", 1)[0]
        self.assertIn(
            "      shard_plan: ${{ steps.shard-plan.outputs.sha256 }}\n", plan
        )
        step = plan.split(
            "      - name: Assign each leg its test files from the pinned timings\n", 1
        )[1].split("\n      - ", 1)[0]
        self.assertIn("SHARDS: ${{ needs.changes.outputs.shards }}", step)
        # A planner failure leaves no digest: the legs collect the whole suite.
        self.assertIn(
            'if python3 -I futureagi/.ci/shard_plan.py plan futureagi "$SHARDS"'
            ' futureagi/.test_durations "$out"; then',
            step,
        )
        self.assertLess(
            plan.index("duration_floors.py apply"),
            plan.index("shard_plan.py plan"),
        )
        upload = plan.split("      - name: Publish the shard plan\n", 1)[1].split(
            "\n      - ", 1
        )[0]
        self.assertIn("if: steps.shard-plan.outputs.sha256 != ''", upload)
        self.assertIn("name: shard-plan", upload)
        # Kept as long as the legs' copies in collected-ids-* (3 days).
        self.assertIn("retention-days: 3\n", upload)
        self.assertEqual(WORKFLOW.count("shard_plan.py plan"), 1)

    def test_a_forced_planner_failure_publishes_no_plan(self):
        # Run the plan step's own script with a planner that always fails: it
        # must warn, exit 0 and leave no sha256 output, so no plan is published
        # and every leg takes the whole-suite path checked above.
        plan = WORKFLOW.split("  plan:\n", 1)[1].split("\n  test:\n", 1)[0]
        step = plan.split(
            "      - name: Assign each leg its test files from the pinned timings\n", 1
        )[1].split("\n      - ", 1)[0]
        script = textwrap.dedent(step.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as temp:
            temp = pathlib.Path(temp)
            fake = temp / "bin"
            fake.mkdir()
            (fake / "python3").write_text(
                "#!/bin/sh\necho planner failed >&2\nexit 1\n"
            )
            (fake / "python3").chmod(0o755)
            output = temp / "github_output"
            output.write_text("")
            result = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", script],
                env={
                    "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}",
                    "RUNNER_TEMP": str(temp),
                    "GITHUB_OUTPUT": str(output),
                    "SHARDS": "{}",
                },
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("::warning title=Shard plan::", result.stdout)
            self.assertNotIn("sha256=", output.read_text())

    def test_the_comparison_runs_whenever_the_shards_ran_and_gates_the_merge(self):
        job = WORKFLOW.split("  collection:\n", 1)[1].split("  backend-tests:\n", 1)[0]
        self.assertIn("    needs: [changes, test]\n", job)
        # Never skipped while the shards ran: the gate passes a skipped job.
        self.assertIn(
            "    if: ${{ !cancelled() && needs.test.result != 'skipped' }}\n", job
        )
        self.assertIn('"$RUNNER_TEMP"/collected/*/collected-ids.txt', job)
        compare = job.split(
            "      - name: Compare the shards' collection records\n", 1
        )[1].split("\n      - ", 1)[0]
        self.assertIn("futureagi/.ci/check_collected_ids.py --legs ", compare)
        self.assertTrue(
            compare.rstrip().endswith('"$RUNNER_TEMP"/collected/*/'), compare
        )
        strict = job.split("  terminal-parity:\n", 1)[1]
        self.assertIn("check_collected_ids.py --terminal", strict)
        self.assertIn(
            "BACKEND_ENFORCE_RUNTIME_SKIPS: ${{ vars.BACKEND_ENFORCE_RUNTIME_SKIPS }}",
            strict,
        )
        self.assertIn("name: backend-runtime-skips", strict)
        self.assertIn(
            "if-no-files-found: ${{ steps.qualification.outcome == 'success' && 'error' || 'ignore' }}",
            strict,
        )
        self.assertIn("SHARDS: ${{ needs.changes.outputs.shards }}", job)
        gate = WORKFLOW.split("  backend-tests:\n", 1)[1]
        self.assertIn("        collection,\n", gate.split("    if:", 1)[0])

    @unittest.skipUnless(shutil.which("jq"), "needs jq")
    def test_the_gate_requires_the_check_whenever_the_shards_ran(self):
        gate = WORKFLOW.split("  backend-tests:\n", 1)[1]
        script = textwrap.dedent(gate.split("        run: |\n", 1)[1])
        jobs = (
            "plan",
            "test",
            "collection",
            "terminal-parity",
            "saml-multiworker",
            "migrated-database",
            "agentic-eval",
            "slim-smoke",
        )
        for selected, internal in itertools.product((True, False), repeat=2):
            value = str(selected).lower()
            wanted = "success" if selected else "skipped"
            needs = {job: {"result": wanted} for job in jobs}
            needs.update(
                {
                    "changes": {
                        "result": "success",
                        "outputs": {
                            "backend": value,
                            "metrics": value,
                            "internal": str(internal).lower(),
                            "executor_base": "false",
                            "update_safety": "true",
                        },
                    },
                    "policy-self-test": {"result": "success"},
                    "update-safety": {"result": "success"},
                    "code-executor-base-pin": {"result": "skipped"},
                }
            )

            def passed(needs=needs):
                return (
                    subprocess.run(
                        ["bash", "-ec", script],
                        env={**os.environ, "NEEDS": json.dumps(needs)},
                        capture_output=True,
                    ).returncode
                    == 0
                )

            self.assertTrue(passed())
            for job in list(needs):
                previous = needs[job]["result"]
                for wrong in {"skipped", "cancelled", "success", "failure"} - {
                    previous
                }:
                    needs[job]["result"] = wrong
                    self.assertFalse(passed(), (job, wrong))
                needs[job]["result"] = previous
            for flag in needs["changes"]["outputs"]:
                previous = needs["changes"]["outputs"][flag]
                needs["changes"]["outputs"][flag] = ""
                self.assertFalse(passed(), flag)
                needs["changes"]["outputs"][flag] = previous


if __name__ == "__main__":
    unittest.main()
