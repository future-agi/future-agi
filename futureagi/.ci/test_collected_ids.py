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
import runpy
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
CI = ROOT / "futureagi/.ci"
# The day the expiry dates in runtime-skips.json were last set. The tests read the
# committed rules as of it, so they do not age.
RULES_DAY = datetime.date(2026, 12, 24)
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


@unittest.skipUnless(plugin, "the plugin needs pytest")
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

    def test_a_retry_replaces_only_a_failed_row_once(self):
        expected = [["a", "test_a", "pass"], ["b", "test_b", "pass"]]
        passed = [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]
        failed = [["setup", "passed"], ["call", "failed"], ["teardown", "passed"]]
        rows = [["a", "test_a", failed], ["b", "test_b", passed]]
        retry = ["a", "test_a", passed]
        checker.check_terminals(expected, checker.apply_retries(rows, [retry]))
        # Without its retry, or failing again, the failed row stays and fails.
        for retries in ([], [["a", "test_a", failed]]):
            with self.assertRaises(ValueError):
                checker.check_terminals(expected, checker.apply_retries(rows, retries))
        # A run-time skip alone passes check_terminals, so a failed test that
        # skips on its retry must be refused before it.
        skipped = [
            ["setup", "passed"],
            ["call", "runtime-skip", "no key"],
            ["teardown", "passed"],
        ]
        checker.check_terminals(expected, [["a", "test_a", skipped], rows[1]])
        # A retry of a test that passed, of an unknown test, a second retry, or
        # a retry that skipped at run time.
        for retries in (
            [["b", "test_b", passed]],
            [["c", "test_c", passed]],
            [retry, retry],
            [["a", "test_a", skipped]],
        ):
            with self.assertRaises(ValueError):
                checker.apply_retries(rows, retries)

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
    # These files' live tests no longer dial a hard-coded local port: they take
    # the CI ClickHouse sidecar through the shared conftest opener, so their
    # measured "local ClickHouse is unavailable" skips cannot happen on CI.
    # Their rules are gone as well.
    SIDECAR = (
        "tracer/tests/test_exact_attribute_detail.py",
        "tracer/tests/test_span_attribute_null_target_grain.py",
    )
    # These session suites create their own databases and run only in the
    # owned-session job; every other run leaves them uncollected (root
    # conftest), so their ch_rehearsal harness skips cannot happen. Their 42
    # measured skips are listed under retired and their rule entries are gone.
    OWNED_SESSIONS = frozenset(
        (CI / "owned-session-modules.txt").read_text().splitlines()
    )
    DAY = RULES_DAY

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
        # platform and ALK source lifecycle suites measured on 1 Dec and 2 live
        # change-discovery tests added later, plus four ready-copy source cases
        # measured on 9 Dec, plus the release's deferred-slice and opt-in skips
        # measured on 12 and 14 Dec, less the 24 Billing V2 made run (see
        # test_retired_measured_skips_have_no_rule), plus its 2 loader skips
        # measured on 15 Dec, less the 320 the 17 Dec integration merges made
        # run, plus the 216 lifecycle skips that now wait for the route test
        # support, less the 3 the 18 Dec round-14 integration made run, less the 1
        # the QA land super-batch (#13023, #12941's managed_models) made run,
        # less the 1 batch r33 made run (#12955's hard_erase), plus the 3 live
        # ClickHouse opt-in tests #13091 added on 19 Dec, less the 3 Slice F
        # tests whose fixture now seeds an Organization (#12733), less the 42
        # harness skips of the owned session suites (see OWNED_SESSIONS), plus
        # the 6 Live View opt-in ALK contract and live-provider tests (#6269),
        # less the 5 omega_hub teardown tests that now run once
        # scripts/omega-hub/teardown_bucket.py is present, less the 1 hosted
        # sandbox job limit skip, now that the cloud overlay's billing.yaml has
        # that row, plus the 23 of the agent engine tests: 16 need the real Omega
        # engine (omega-engine-gates.yml runs them), 7 are cases that do not apply.
        # Each is under an exact, ticketed, owned and expiring rule.
        # The SIDECAR files' 2 skips are left out (see SIDECAR).
        self.assertEqual(self.MEASURED["total"], 599)
        self.assertEqual(
            sum(pair["tests"] for pair in self.MEASURED["pairs"]),
            self.MEASURED["total"],
        )
        kept = {
            **self.MEASURED,
            "pairs": [
                p for p in self.MEASURED["pairs"] if p["file"] not in self.SIDECAR
            ],
        }
        error, report, _ = self.report(
            self.measured_rows(kept), files=self.measured_files()
        )
        self.assertIsNone(error)
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["rule_problems"], [])
        self.assertEqual(len(report["allowed"]), self.MEASURED["total"] - 2)

    def test_enforced_a_measured_oss_run_passes(self):
        # Every skipped test of a real merge group on 22 Nov. An oss run also
        # skips the tests that import the private package, under its own names.
        # It was measured before #4296 made the retired suites run; their skips
        # there had the same reasons and counts as on the internal run, and
        # none of those files imports the private package. They are left out,
        # and so are the hourly-state file's 2 skips (see HOURLY). What was
        # kept is exactly what #4296's landing merge group measured, file by
        # file: 274 skips (artifact backend-runtime-skips 14893650282), less
        # the SIDECAR files' 2 since.
        self.assertEqual(self.MEASURED_OSS["total"], 1815)
        retired = set(self.RETIRED["files"])
        self.assertEqual(len(retired), 46)
        self.assertNotIn(self.HOURLY, retired)
        retired.add(self.HOURLY)
        retired.update(self.SIDECAR)
        retired.update(self.OWNED_SESSIONS)
        kept = {
            **self.MEASURED_OSS,
            "pairs": [
                p for p in self.MEASURED_OSS["pairs"] if p["file"] not in retired
            ],
        }
        dropped = self.MEASURED_OSS["total"] - sum(p["tests"] for p in kept["pairs"])
        self.assertEqual(dropped, 1542 + 2 + 2 + 42)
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
        for path in [
            *self.RETIRED["files"],
            self.HOURLY,
            *self.SIDECAR,
            *self.OWNED_SESSIONS,
        ]:
            with self.subTest(path=path):
                self.assertFalse(any(path in rule["files"] for rule in rules))

    def test_retired_measured_skips_have_no_rule(self):
        # Billing V2 (#10222) ships the three modules these TH-13800 skips waited
        # for, so their 24 tests run. On 17 Dec #12171 and #11921 ship three
        # more and #11019 drops one import, so 320 more run. On 18 Dec the
        # round-14 integration ships agentcc.models.managed_tool_price_rate, so 3
        # more run, and the QA land super-batch ships
        # agentcc.serializers.managed_models (#12941), so 1 more runs. On 19 Dec
        # batch r33 ships accounts.services.hard_erase (#12955), so 1 more runs.
        # The Slice F fixture seeds its Organization (#12733), so 3 more run.
        # The owned session suites run in their own job, so their 42 harness
        # skips are retired as well. The Omega Hub local teardown script now
        # ships, so its 5 teardown skips are retired too. The cloud overlay's
        # billing.yaml has the hosted sandbox job limit row, so 1 more runs.
        # Their files may keep other rules, so the skip itself, by file and
        # reason, must be unexpected again.
        retired = self.MEASURED["retired"]["pairs"]
        self.assertEqual(sum(pair["tests"] for pair in retired), 400)
        self.assertFalse(
            {(p["file"], p["reason"]) for p in retired}
            & {(p["file"], p["reason"]) for p in self.MEASURED["pairs"]}
        )
        rules = self.rules()
        for row in self.measured_rows({"pairs": retired}):
            with self.subTest(test=row["test"], reason=row["skips"][0]["reason"]):
                self.assertIsNone(checker.allowing_rule(row, rules))
        _, report, _ = self.report(
            self.measured_rows({"pairs": retired}),
            files={pair["file"] for pair in retired},
            partial=True,
        )
        self.assertEqual(len(report["tests"]), 400)
        self.assertEqual(report["allowed"], [])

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
        # installed and its suites run. #13091 adds 3 live opt-in tests; the
        # 42 of the owned session suites left it (see OWNED_SESSIONS).
        self.assertEqual(sum(rules[0]["files"].values()), 214)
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

    def test_every_committed_rule_expires_within_45_days_of_the_day_it_was_set(self):
        for rule in self.rules():
            days = (datetime.date.fromisoformat(rule["expires"]) - self.DAY).days
            self.assertTrue(0 <= days <= checker.MAX_RUNTIME_SKIP_DAYS, rule)
            self.assertTrue(rule["issue"].startswith("TH-"), rule)
            self.assertTrue(rule["owner"].strip(), rule)

    def test_an_expired_rule_allows_nothing_and_fails_the_check(self):
        pair = self.measured("test_derived_metric_user_rules_clickhouse")
        last = max(rule["expires"] for rule in self.rules())
        rules = self.rules(
            today=datetime.date.fromisoformat(last) + datetime.timedelta(days=1)
        )
        rule = next(rule for rule in rules if pair["file"] in rule["files"])
        self.assertTrue(all(rule["expired"] for rule in rules))
        error, report, out = self.report(
            self.rows([(pair["file"], pair["reason"])]), rules=rules, files=set()
        )
        self.assertEqual(
            error,
            "1 eligible tests reported unexpected runtime skips; 1 runtime-skip rule problems",
        )
        self.assertEqual(report["allowed"], [])
        self.assertIn(f"expired on {rule['expires']}", report["rule_problems"][0])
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
                        "expires": RULES_DAY.isoformat(),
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
            "expires": RULES_DAY.isoformat(),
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
        longest = RULES_DAY + datetime.timedelta(days=checker.MAX_RUNTIME_SKIP_DAYS)
        too_long = longest + datetime.timedelta(days=1)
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
                json.dumps([{**good, "expires": too_long.isoformat()}]),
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
                            "expires": longest.isoformat(),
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


@unittest.skipUnless(plugin, "the plugin needs pytest")
class WorkerNeutralReasonTest(unittest.TestCase):
    """Under pytest-xdist a skip reason must match the rule one process matches."""

    REASON = (
        "Skipped: refusing to run outside the ch_rehearsal harness "
        "(CH25_DATABASE={!r}); set CH25_DATABASE=ch_rehearsal"
    )
    WORKER = {"FI_XDIST_BASE_CH_DATABASE": "test_tfc", "CH25_DATABASE": "test_tfc_gw2"}

    def rehearsal_rule(self):
        # The committed ch_rehearsal rule is retired (the session suites now
        # create their own databases); an exact rule of the same shape stands in.
        return re.compile("^(?:" + re.escape(self.REASON.format("test_tfc")) + ")$")

    def test_a_worker_s_database_reads_as_the_one_process_database(self):
        raw = self.REASON.format("test_tfc_gw2")
        neutral = plugin.worker_neutral_reason(raw, self.WORKER)
        self.assertEqual(neutral, self.REASON.format("test_tfc"))
        # The committed rule stays exact: it matches the one-process words only.
        self.assertTrue(self.rehearsal_rule().search(neutral))
        self.assertFalse(self.rehearsal_rule().search(raw))

    def test_one_process_reasons_are_unchanged(self):
        for environ in (
            {},
            {"CH25_DATABASE": "test_tfc"},
            {"FI_XDIST_BASE_CH_DATABASE": "test_tfc", "CH25_DATABASE": "test_tfc"},
        ):
            with self.subTest(environ=environ):
                reason = self.REASON.format("test_tfc_gw2")
                self.assertEqual(plugin.worker_neutral_reason(reason, environ), reason)

    def test_another_worker_s_database_is_not_rewritten(self):
        reason = self.REASON.format("test_tfc_gw1")
        self.assertEqual(plugin.worker_neutral_reason(reason, self.WORKER), reason)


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

    def test_gce_shards_keep_the_hosted_merge_group_names(self):
        queue = {"GITHUB_EVENT_NAME": "merge_group"}
        # Unset, empty and hosted: today's names, unchanged.
        for value in (None, "", "hosted"):
            env = dict(queue)
            if value is not None:
                env["BACKEND_SHARD_RUNNER"] = value
            with self.subTest(runner=value):
                self.assertEqual(checker.shard_prefix(env), "backend / ")
        # The GCE shard run's job "backend" calls the trusted workflow: the
        # same "backend / <suite> shard <n>" names as hosted in a merge group.
        self.assertEqual(
            checker.shard_prefix({**queue, "BACKEND_SHARD_RUNNER": "gce"}),
            "backend / ",
        )
        self.assertEqual(
            checker.shard_prefix(
                {"GITHUB_EVENT_NAME": "pull_request", "BACKEND_SHARD_RUNNER": "hosted"}
            ),
            "",
        )
        # Only the enumerated values; a caller cannot choose a free-form name.
        for bad in ("GCE", "gce / ", "self-hosted", "a / b", "gce\n"):
            with self.subTest(runner=bad), self.assertRaises(ValueError):
                checker.shard_prefix({**queue, "BACKEND_SHARD_RUNNER": bad})
        # GCE shards serve upstream merge groups only: never a pull request,
        # a push, or a caller with its own prefix (Retarget proof).
        for env in (
            {"GITHUB_EVENT_NAME": "pull_request"},
            {"GITHUB_EVENT_NAME": "push"},
            {**queue, "BACKEND_JOB_PREFIX": "retarget-backend / "},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                checker.shard_prefix({**env, "BACKEND_SHARD_RUNNER": "gce"})

    def test_gce_receipts_come_from_the_named_gce_run(self):
        own = {
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_RUN_ID": "100",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        # Hosted: this run and attempt, as before.
        self.assertEqual(checker.shard_run(own), ("100", 2))
        hosted = {**own, "BACKEND_SHARD_RUNNER": "hosted"}
        self.assertEqual(checker.shard_run(hosted), ("100", 2))
        gce = {**own, "BACKEND_SHARD_RUNNER": "gce"}

        def named(run_id, attempt):
            return checker.shard_run(
                {
                    **gce,
                    "BACKEND_SHARD_RUN_ID": run_id,
                    "BACKEND_SHARD_RUN_ATTEMPT": attempt,
                }
            )

        self.assertEqual(named("200", "1"), ("200", 1))
        for run_id, attempt in (
            ("", "1"),
            ("200", ""),
            ("0", "1"),
            ("2x", "1"),
            ("200", "0"),
            ("100", "1"),
        ):
            with (
                self.subTest(run_id=run_id, attempt=attempt),
                self.assertRaises(ValueError),
            ):
                named(run_id, attempt)

    def test_the_workflow_names_the_gce_run_only_for_the_gce_leg(self):
        parity = re.search(r"(?m)^  terminal-parity:\n((?:    .*\n|\n)*)", WORKFLOW)[1]
        for line in (
            "BACKEND_SHARD_RUNNER: ${{ needs.gce.outputs.leg == 'gce' && 'gce' || 'hosted' }}",
            "BACKEND_SHARD_RUN_ID: ${{ needs.gce.outputs.leg == 'gce' && needs.gce.outputs.run_id || '' }}",
            "BACKEND_SHARD_RUN_ATTEMPT: ${{ needs.gce.outputs.leg == 'gce' && needs.gce.outputs.run_attempt || '' }}",
        ):
            self.assertIn(line, parity)
        gce = (ROOT / ".github/workflows/backend-queue-gce.yml").read_text()
        self.assertIn('\n  backend:\n    # Named "backend"', gce)
        self.assertIn("    name: backend\n", gce.split("\n  backend:\n", 1)[1])
        self.assertEqual(checker.GCE_SHARD_PREFIX, "backend / ")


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
            patch.object(checker, "run_date", return_value=RULES_DAY),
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
                    "after 180 s of reading, the run's listings still do not show"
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

    def test_gce_leg_reads_the_gce_run_and_requires_its_receipts(self):
        # Constructed payloads (no GCE run exists yet): merge group run 100,
        # attempt 3; its GCE shard run 200, attempt 1, with the hosted names.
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
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_RUN_ID": "100",
            "GITHUB_RUN_ATTEMPT": "3",
            "GITHUB_REPOSITORY": "fixture/repo",
            "GITHUB_SHA": "c" * 40,
            "SHARDS": matrix,
            "BACKEND_SHARD_RUNNER": "gce",
            "BACKEND_SHARD_RUN_ID": "200",
            "BACKEND_SHARD_RUN_ATTEMPT": "1",
        }
        jobs = [
            {
                "name": f"backend / pytest shard {n}",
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
        receipts = [
            {
                "sha": env["GITHUB_SHA"],
                "run": "200",
                "attempt": 1,
                "suite": "main",
                "group": n,
                "ee": "oss",
                "db": "schema",
                "durations": "0" * 64,
                "temporal": "1" * 64,
                "matrix": hashlib.sha256(matrix.encode()).hexdigest(),
            }
            for n in (1, 2)
        ]
        rows = [
            [
                str(n),
                f"test_{n}",
                [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]],
            ]
            for n in (1, 2)
        ]
        endpoints = []

        def pages(endpoint, field):
            endpoints.append(endpoint)
            return jobs if field == "jobs" else artifacts

        def artifact(a, repo):
            n = a["id"]
            return (
                receipts[n - 1],
                [rows[n - 1]],
                "same-order",
                [r[:2] + ["pass"] for r in rows] if n == 1 else None,
            )

        superseded = "absent or superseded producer"
        with (
            patch.dict(os.environ, env),
            patch.object(checker, "pages", side_effect=pages),
            patch.object(checker, "verify_artifact", side_effect=artifact),
            patch.object(checker, "run_date", return_value=RULES_DAY) as dated,
            patch.object(checker.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            checker.verify_run()
            # Listings come from the GCE run; the rule date from this run.
            self.assertTrue(endpoints)
            gce_root = "repos/fixture/repo/actions/runs/200/"
            self.assertTrue(all(e.startswith(gce_root) for e in endpoints))
            dated.assert_called_with("repos/fixture/repo/actions/runs/100")
            # A receipt of this run (or any other) is not the GCE producer's.
            for run in ("100", "201"):
                with self.subTest(run=run), patch.dict(receipts[1], run=run):
                    with self.assertRaisesRegex(ValueError, superseded):
                        checker.verify_run()
            # The jobs of the GCE run carry no extra name segment.
            for job in jobs:
                job["name"] = job["name"].replace("backend / ", "backend / gce / ")
            with self.assertRaises(ValueError):
                checker.verify_run()

    def test_a_preempted_gce_shard_is_read_from_its_hosted_rerun(self):
        # Constructed payloads: merge group run 100, attempt 3; its GCE shard
        # run 200, attempt 1. Shard 2's GCE runner was lost (spot preemption):
        # it ran again in run 100 as "backend / pytest shard 2 (hosted rerun)".
        matrix = json.dumps(
            {
                "include": [
                    {"suite": "main", "name": "pytest", "group": n} for n in (1, 2)
                ]
            }
        )
        rerun = json.dumps(
            {"include": [{"suite": "main", "name": "pytest", "group": 2}]}
        )
        temp = self.enterContext(tempfile.TemporaryDirectory())
        env = {
            "RUNNER_TEMP": temp,
            "GITHUB_STEP_SUMMARY": str(pathlib.Path(temp) / "summary"),
            "GITHUB_EVENT_NAME": "merge_group",
            "GITHUB_RUN_ID": "100",
            "GITHUB_RUN_ATTEMPT": "3",
            "GITHUB_REPOSITORY": "fixture/repo",
            "GITHUB_SHA": "c" * 40,
            "SHARDS": matrix,
            "BACKEND_SHARD_RUNNER": "gce",
            "BACKEND_SHARD_RUN_ID": "200",
            "BACKEND_SHARD_RUN_ATTEMPT": "1",
            "BACKEND_SHARD_RERUN": rerun,
        }

        def job(name, attempt, conclusion="success"):
            return {
                "name": name,
                "run_attempt": attempt,
                "conclusion": conclusion,
                "started_at": "2026-11-22T10:01:00Z",
                "completed_at": "2026-11-22T10:11:00Z",
            }

        gce_jobs = [
            job("backend / pytest shard 1", 1),
            job("backend / pytest shard 2", 1, "failure"),
        ]
        own_jobs = [job("backend / pytest shard 2 (hosted rerun)", 3)]
        gce_artifacts = [
            {"name": "collected-ids-main-1", "id": 1, "digest": "sha256:fixture"}
        ]
        own_artifacts = [
            {"name": "collected-ids-main-2", "id": 2, "digest": "sha256:fixture"}
        ]
        common = {
            "sha": env["GITHUB_SHA"],
            "suite": "main",
            "ee": "oss",
            "db": "schema",
            "durations": "0" * 64,
            "temporal": "1" * 64,
            "matrix": hashlib.sha256(matrix.encode()).hexdigest(),
        }
        receipts = {
            1: dict(common, run="200", attempt=1, group=1),
            2: dict(common, run="100", attempt=3, group=2),
        }
        rows = [
            [
                str(n),
                f"test_{n}",
                [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]],
            ]
            for n in (1, 2)
        ]
        endpoints = []
        own_listing = {"jobs": own_jobs, "artifacts": own_artifacts}
        own_reads = []

        def pages(endpoint, field):
            # The GCE run's listings: read with retries, as for a hosted run.
            endpoints.append(endpoint)
            return gce_jobs if field == "jobs" else gce_artifacts

        def own_api(args, **kwargs):
            # This run's listings after the rerun: CappedPages, one page each.
            own_reads.append((args[0], kwargs))
            field = "jobs" if "/jobs?" in args[0] else "artifacts"
            rows_listed = own_listing[field]
            return {"total_count": len(rows_listed), field: rows_listed}

        def artifact(a, repo):
            n = a["id"]
            return (
                receipts[n],
                [rows[n - 1]],
                "same-order",
                [r[:2] + ["pass"] for r in rows] if n == 1 else None,
            )

        own_root = "repos/fixture/repo/actions/runs/100"
        superseded = "absent or superseded producer"
        with (
            patch.dict(os.environ, env),
            patch.object(checker, "pages", side_effect=pages),
            patch.object(checker, "gh_api", side_effect=own_api),
            patch.object(checker, "verify_artifact", side_effect=artifact),
            patch.object(checker, "run_date", return_value=RULES_DAY),
            patch.object(checker.time, "sleep") as slept,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            checker.verify_run()
            # Shard 1 from the GCE run, shard 2 from this run's rerun job.
            gce_root = "repos/fixture/repo/actions/runs/200/"
            self.assertTrue(endpoints)
            self.assertTrue(all(e.startswith(gce_root) for e in endpoints))
            # This run's listings are read once after a rerun, no settle
            # rounds (each is REST calls only a routed group spends), after
            # a fixed wait that costs no call: one try per page, never retried.
            self.assertEqual(
                own_reads,
                [
                    (f"{own_root}/jobs?filter=all&per_page=30&page=1", {"once": True}),
                    (f"{own_root}/artifacts?per_page=100&page=1", {"once": True}),
                ],
            )
            self.assertEqual(checker.RERUN_SETTLE_PAUSES, ())
            self.assertEqual(checker.RERUN_PAGE_CAP, 4)
            waits = [c.args[0] for c in slept.call_args_list if c.args]
            self.assertEqual(waits, [checker.RERUN_LISTING_WAIT])
            # The rerun's receipt must be this run's, at this attempt.
            for field, value in (("run", "200"), ("attempt", 1)):
                with self.subTest(field=field), patch.dict(receipts[2], {field: value}):
                    with self.assertRaisesRegex(ValueError, superseded):
                        checker.verify_run()
            # The lost GCE shard never qualifies in place of a missing rerun,
            # and the read is not repeated.
            own_reads.clear()
            with (
                patch.dict(own_listing, jobs=[], artifacts=[]),
                self.assertRaisesRegex(ValueError, "shard 2 \\(hosted rerun\\)"),
            ):
                checker.verify_run()
            self.assertEqual(len(own_reads), 2)
            # A listing that needs more pages than the cap allows (a later
            # attempt lists every attempt's jobs) is refused after one page.
            own_reads.clear()
            with (
                patch.dict(own_listing, jobs=own_jobs * 124),
                self.assertRaisesRegex(ValueError, "past the 4-page read budget"),
            ):
                checker.verify_run()
            self.assertEqual(len(own_reads), 1)
            # A failed rerun is an unsuccessful producer.
            with (
                patch.dict(own_jobs[0], conclusion="failure"),
                self.assertRaisesRegex(ValueError, "unsuccessful producer for main/2"),
            ):
                checker.verify_run()
            # A rerun only follows the GCE leg, and only of planned shards.
            three = {"include": [{"suite": "main", "name": "pytest", "group": 3}]}
            invalid = "invalid hosted rerun plan"
            for changes, message in (
                ({"BACKEND_SHARD_RUNNER": "hosted"}, "follows the GCE leg only"),
                ({"BACKEND_SHARD_RERUN": json.dumps(three)}, invalid),
                ({"BACKEND_SHARD_RERUN": json.dumps({"include": []})}, invalid),
            ):
                with self.subTest(changes=changes), patch.dict(os.environ, changes):
                    with self.assertRaisesRegex(ValueError, message):
                        checker.verify_run()
        # A 403 or 429 on this run's listing stops the read at once: one try,
        # no pause, and the verdict fails.
        for stderr in (b"gh: HTTP 429: rate limit exceeded", b"gh: HTTP 403"):
            tries = []

            def refused(cmd, stderr=stderr, tries=tries, **_):
                tries.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, b"", stderr)

            with (
                self.subTest(stderr=stderr),
                patch.dict(os.environ, env),
                patch.object(checker, "pages", side_effect=pages),
                patch.object(checker.subprocess, "run", side_effect=refused),
                patch.object(checker, "run_date", return_value=RULES_DAY),
                patch.object(checker.time, "sleep") as slept,
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(checker.GhApiError),
            ):
                checker.verify_run()
            self.assertEqual(len(tries), 1)
            waits = [c.args[0] for c in slept.call_args_list if c.args]
            self.assertEqual(waits, [checker.RERUN_LISTING_WAIT])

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
            patch.object(checker, "run_date", return_value=RULES_DAY),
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
        self.assertEqual(sum(pauses), 180)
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
        self.assertEqual(checker.API_RETRY_CUTOFF_SECONDS, 180 + 300 + 60)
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
        # 15 minutes, as before the GCE route, unless the shards ran on the
        # GCE pool; only that leg can add the read after a hosted rerun.
        found = re.search(
            r"(?m)^    timeout-minutes: \$\{\{ needs\.gce\.outputs\.leg == 'gce'"
            r" && (\d+) \|\| (\d+) \}\}$",
            job,
        )
        gce_minutes, minutes = int(found.group(1)), int(found.group(2))
        self.assertEqual((gce_minutes, minutes), (17, 15))
        # The last pause ends by the cutoff, one try may then run its 60 s and
        # the downloads and checks after recovery take about 60 s. After a
        # hosted rerun, this run's listings are read once more: the wait before
        # that read, then one try per page, each up to its 60 s, never retried.
        # The job's other steps take about 60 s.
        attempt = checker.API_ATTEMPT_TIMEOUT_SECONDS
        recovered = checker.API_RETRY_CUTOFF_SECONDS + attempt + 60
        self.assertLessEqual(recovered + 60, minutes * 60)
        rerun = checker.RERUN_LISTING_WAIT + checker.RERUN_PAGE_CAP * attempt
        worst = recovered + rerun + 60
        self.assertEqual(checker.RERUN_SETTLE_PAUSES, ())
        self.assertLessEqual(worst, gce_minutes * 60)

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

    def test_failed_ids_are_full_and_written_only_when_the_session_ends(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            long = "x" * (plugin.SHOWN_ID_LENGTH + 50)
            (root / "test_mixed.py").write_text(
                "import pytest\n\n"
                f"@pytest.mark.parametrize('v', ['ok', 'a b', {long!r}])\n"
                "def test_value(v):\n    assert v == 'ok'\n\n"
                "@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError\n\n"
                "def test_teardown(broken): pass\n"
            )
            failed = root / "failed.txt"
            result = self.pytest_run(
                root, f"--ci-failed-ids={failed}", "test_mixed.py", check=False
            )
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(
                failed.read_text().splitlines(),
                [
                    "test_mixed.py::test_value[a b]",
                    f"test_mixed.py::test_value[{long}]",
                    "test_mixed.py::test_teardown",
                ],
            )
            # The retry reads the same file as its arguments (pytest's @file).
            retry = self.pytest_run(root, f"@{failed}", check=False)
            # Exactly those three: the teardown error counts its passed call too.
            self.assertIn("2 failed, 1 passed, 1 error", retry.stdout)
            (root / "test_hang.py").write_text(
                "import time\n\ndef test_hang():\n    time.sleep(30)\n"
            )
            failed.unlink()
            result = self.pytest_run(
                root,
                "--ci-test-timeout=1",
                f"--ci-failed-ids={failed}",
                "test_hang.py",
                check=False,
                timeout=25,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(failed.exists())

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

    def test_a_crashed_xdist_worker_s_test_is_recorded_as_failed(self):
        # The controller's crash report has no ci_terminal_status and never
        # reaches teardown: the test still gets a failed row and a retry id.
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_crash.py").write_text(
                "import os\n\ndef test_ok(): pass\n\ndef test_crash(): os._exit(1)\n"
            )
            terminal = root / "terminal.jsonl"
            terminal.write_text("")
            failed = root / "failed.txt"
            result = self.pytest_run(
                root,
                "-p",
                "xdist.plugin",
                "-n",
                "1",
                "--max-worker-restart=0",
                f"--ci-terminal-ids={terminal}",
                f"--ci-failed-ids={failed}",
                "test_crash.py",
                check=False,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("AttributeError", result.stdout + result.stderr)
            rows = {
                row[1]: row[2]
                for row in map(json.loads, terminal.read_text().splitlines())
            }
            self.assertIn("test_crash.py::test_crash", rows, rows)
            self.assertTrue(
                any(
                    status == "failed"
                    for _, status, *_ in rows["test_crash.py::test_crash"]
                ),
                rows,
            )
            self.assertIn("test_crash.py::test_crash", failed.read_text().splitlines())

    @unittest.skipUnless(importlib.util.find_spec("xdist"), "pytest-xdist absent")
    def test_an_xdist_shard_that_lost_queued_tests_names_none_to_retry(self):
        # The watchdog ends one worker of two. The session still finishes, but
        # the tests queued on that worker never run: retrying the one failed
        # test would turn the shard green without them.
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_queue.py").write_text(
                "import time\nimport pytest\n\n"
                "@pytest.mark.parametrize('value', range(40))\n"
                "def test_value(value):\n"
                "    time.sleep(30 if value == 0 else 0.2)\n"
            )
            terminal = root / "terminal.jsonl"
            failed = root / "failed.txt"
            result = self.pytest_run(
                root,
                "-p",
                "xdist",
                "-n",
                "2",
                "--max-worker-restart=0",
                "--dist",
                "worksteal",
                "--ci-test-timeout=2",
                f"--ci-hang-dump={root / 'hang.txt'}",
                f"--ci-terminal-ids={terminal}",
                f"--ci-failed-ids={failed}",
                check=False,
                timeout=60,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            rows = [json.loads(line) for line in terminal.read_text().splitlines()]
            lost = 40 - len(rows)
            self.assertGreater(lost, 0, result.stdout)
            self.assertEqual(
                [row[1] for row in rows if ["???", "failed"] in row[2]],
                ["test_queue.py::test_value[0]"],
            )
            self.assertFalse(failed.exists())
            self.assertIn(f"{lost} tests never ran", result.stdout)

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

    @unittest.skipUnless(importlib.util.find_spec("xdist"), "pytest-xdist absent")
    def test_xdist_receipts_match_one_process(self):
        # Backend CI's BACKEND_PYTEST_WORKERS runs the shard with -n. The
        # workers and the controller all load this plugin: each receipt must
        # still hold every test once, as in one process.
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "test_cases.py").write_text(
                textwrap.dedent("""\
                    import os
                    import pytest
                    import unittest

                    # As tfc/settings/xdist_isolation.py names each worker's
                    # ClickHouse database.
                    worker = os.environ.get("PYTEST_XDIST_WORKER")
                    os.environ["CH25_DATABASE"] = (
                        f"test_tfc_{worker}" if worker else "test_tfc"
                    )
                    if worker:
                        os.environ["FI_XDIST_BASE_CH_DATABASE"] = "test_tfc"

                    def test_names_its_database():
                        database = os.environ["CH25_DATABASE"]
                        pytest.skip(f"outside the harness (CH25_DATABASE={database!r})")

                    @pytest.mark.parametrize("value", range(6))
                    def test_value(value): pass

                    @pytest.mark.skip(reason="declared")
                    def test_declared(): pass

                    def test_runtime(): pytest.skip("missing service")

                    @pytest.mark.xfail(strict=True)
                    def test_expected_failure(): assert False

                    class Cases(unittest.TestCase):
                        def test_sub(self):
                            for value in (1, 2):
                                with self.subTest(value=value):
                                    self.assertGreater(value, 0)
                    """)
            )
            inventory = root / "expected.json"
            self.pytest_run(root, "--collect-only", f"--ci-eligible-ids={inventory}")
            expected = json.loads(inventory.read_text())
            receipts = {}
            for workers in ("0", "3"):
                collected = root / f"collected-{workers}.txt"
                terminal = root / f"terminal-{workers}.jsonl"
                failed = root / f"failed-{workers}.txt"
                self.pytest_run(
                    root,
                    "-p",
                    "xdist",
                    "-n",
                    workers,
                    "--max-worker-restart=0",
                    "--dist",
                    "worksteal",
                    f"--ci-collected-ids={collected}",
                    f"--ci-terminal-ids={terminal}",
                    f"--ci-failed-ids={failed}",
                )
                rows = [json.loads(line) for line in terminal.read_text().splitlines()]
                checker.check_terminals(expected, rows)
                self.assertEqual(failed.read_text(), "")
                receipts[workers] = (
                    collected.read_text(),
                    sorted(map(json.dumps, rows)),
                )
            self.assertEqual(len(receipts["3"][1]), len(expected))
            # A skip that names the worker's database reads as in one process.
            terminal = "".join(receipts["3"][1])
            self.assertIn("CH25_DATABASE='test_tfc')", terminal)
            self.assertNotIn("test_tfc_gw", terminal)
            self.assertEqual(receipts["3"], receipts["0"])

    # One xdist worker running one test under the run's test lock.
    HOLDER = textwrap.dedent("""\
        import importlib.util, sys, time
        spec = importlib.util.spec_from_file_location("collected_ids", sys.argv[1])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        lock, name, exclusive, seconds, log = sys.argv[2:]
        with module.hold_test_lock(lock, exclusive=exclusive == "1"):
            with open(log, "a") as out:
                out.write(name + "-start\\n")
            time.sleep(float(seconds))
            with open(log, "a") as out:
                out.write(name + "-end\\n")
        """)

    def hold(self, lock, name, exclusive, seconds, log):
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                self.HOLDER,
                str(CI / "collected_ids.py"),
                str(lock),
                name,
                "1" if exclusive else "0",
                str(seconds),
                str(log),
            ]
        )

    def lock_order(self, *tests):
        """Start each (name, exclusive, seconds) once the previous one waits or runs."""
        with tempfile.TemporaryDirectory() as temp:
            lock, log = pathlib.Path(temp) / "run.lock", pathlib.Path(temp) / "log"
            log.touch()
            workers = []
            for test in tests:
                workers.append(self.hold(lock, *test, log))
                time.sleep(0.4)
            for worker in workers:
                self.assertEqual(worker.wait(timeout=30), 0)
            return log.read_text().split()

    def test_shared_tests_run_together(self):
        self.assertEqual(
            self.lock_order(("a", False, 1.5), ("b", False, 0.1)),
            ["a-start", "b-start", "b-end", "a-end"],
        )

    def test_an_exclusive_test_waits_for_running_tests_and_goes_before_new_ones(self):
        # c asks while a runs and x waits: without the gate flock lets c in at
        # once, and x could wait for as long as other tests keep coming.
        self.assertEqual(
            self.lock_order(("a", False, 2.0), ("x", True, 1.0), ("c", False, 0.1)),
            ["a-start", "a-end", "x-start", "x-end", "c-start", "c-end"],
        )

    def test_the_lock_of_a_worker_that_died_is_released(self):
        with tempfile.TemporaryDirectory() as temp:
            lock = pathlib.Path(temp) / "run.lock"
            dead = self.hold(lock, "a", True, 60, os.devnull)
            time.sleep(0.4)
            dead.kill()
            dead.wait()
            with plugin.hold_test_lock(str(lock), exclusive=True):
                pass

    @unittest.skipUnless(importlib.util.find_spec("xdist"), "pytest-xdist absent")
    def test_an_exclusive_test_runs_alone_under_xdist(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            log = root / "log"
            (root / "pytest.ini").write_text(
                "[pytest]\nmarkers =\n    exclusive: runs alone\n"
            )
            (root / "test_cases.py").write_text(
                textwrap.dedent(f"""\
                    import time
                    import pytest

                    def log(event):
                        with open({str(log)!r}, "a") as out:
                            out.write(event + "\\n")

                    @pytest.mark.exclusive
                    def test_alone():
                        log("x-start")
                        time.sleep(1)
                        log("x-end")

                    @pytest.mark.parametrize("value", range(9))
                    def test_busy(value):
                        log(f"b{{value}}-start")
                        time.sleep(0.3)
                        log(f"b{{value}}-end")
                    """)
            )
            self.pytest_run(root, "-p", "xdist", "-n", "3", "--dist", "worksteal")
            events = log.read_text().split()
            alone = events.index("x-start")
            self.assertEqual(events[alone + 1], "x-end")
            # Every busy test that started before it had ended.
            for event in events[:alone]:
                if event.endswith("-start"):
                    self.assertIn(event[: -len("start")] + "end", events[:alone])
            # In one process the marker changes nothing and nothing waits.
            log.unlink()
            self.pytest_run(root)
            self.assertEqual(len(log.read_text().split()), 20)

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
        # Failed tests are re-run once, with a receipt of their own.
        self.assertIn('--ci-failed-ids="$retry/failed-ids.txt"', shard)
        self.assertIn('"@$retry/failed-ids.txt"', shard)
        self.assertIn("retried=$RUNNER_TEMP/shard-receipt/terminal-retry.jsonl", shard)
        self.assertIn(
            "            futureagi/flaky-tests-${{ matrix.suite }}-${{ matrix.group }}.json\n",
            shard,
        )

    @staticmethod
    def evaluate(expression, event, test="success", leg=""):
        """A GitHub `if:` or strategy expression over the contexts these use."""
        values = {
            "github.event_name": event,
            "needs.test.result": test,
            "needs.gce.outputs.leg": leg,
        }
        # An unknown context raises KeyError, so a new term fails the test.
        python = re.sub(
            r"\b[a-z_]+(?:\.[a-z_-]+)+", lambda m: repr(values[m.group(0)]), expression
        )
        python = python.replace("!cancelled()", "True")
        python = python.replace("&&", " and ").replace("||", " or ")
        return eval(re.sub(r"!(?!=)", " not ", python))  # noqa: S307

    def test_a_merge_group_stops_at_its_first_red_shard(self):
        # Both matrices run the shard steps (backend_shard_steps), whose Run
        # shard exits red only after the failed tests' one retry. Pull requests
        # and pushes run every shard, for the full list of failures.
        jobs = {
            "test": WORKFLOW.split("\n  test:\n", 1)[1].split(
                "\n  saml-multiworker:\n"
            )[0],
            "gce-rerun": WORKFLOW.split("\n  gce-rerun:\n", 1)[1].split(
                "\n  gce-records:\n"
            )[0],
        }
        self.assertEqual(WORKFLOW.count("fail-fast:"), len(jobs))
        for name, job in jobs.items():
            with self.subTest(name):
                self.assertIn("    steps: ", job)
                found = re.search(r"^      fail-fast: \$\{\{ (.*) \}\}$", job, re.M)
                self.assertIsNotNone(found)
                for event, stops in (
                    ("merge_group", True),
                    ("pull_request", False),
                    ("push", False),
                    ("workflow_dispatch", False),
                ):
                    self.assertIs(self.evaluate(found.group(1), event), stops, event)

    def test_the_comparison_is_skipped_only_for_a_red_merge_group(self):
        # Collection and terminal parity run whenever the shards ran, except in
        # a merge group whose hosted shards failed or were cancelled: fail-fast
        # left records missing, and the gate is red without them (it needs
        # both to succeed). The GCE leg (hosted test skipped) always runs them.
        cases = [
            (event, test, leg, ran)
            for event in ("pull_request", "push", "merge_group")
            for test, leg, ran in (
                ("success", "", True),
                ("failure", "", event != "merge_group"),
                ("cancelled", "", event != "merge_group"),
                ("skipped", "gce", True),
                ("skipped", "", False),
            )
        ]
        for name in ("collection", "terminal-parity"):
            job = WORKFLOW.split(f"\n  {name}:\n", 1)[1]
            found = re.search(r"^    if: \$\{\{ (.*) \}\}$", job, re.M)
            for event, test, leg, ran in cases:
                with self.subTest(name, event=event, test=test, leg=leg):
                    self.assertIs(self.evaluate(found.group(1), event, test, leg), ran)

    def test_the_comparison_runs_whenever_the_shards_ran_and_gates_the_merge(self):
        job = WORKFLOW.split("  collection:\n", 1)[1].split("  backend-tests:\n", 1)[0]
        # queue-pool only picks the runner pool (hosted unless opted in). The
        # shards ran as the hosted test job, or on the GCE pool (gce leg, read
        # to the end by gce-result before the records are compared), with any
        # shard whose GCE runner was lost re-run hosted (gce-rerun). The GCE
        # run's records reach it through gce-records (a copy into this run).
        collection = job.split("  terminal-parity:\n", 1)[0]
        self.assertIn(
            "    needs: [changes, test, queue-pool, gce, gce-records, gce-result,"
            " gce-rerun]\n",
            collection,
        )
        # No permissions block of its own (the workflow's contents: read):
        # every download reads this run's own artifacts.
        self.assertNotIn("\n    permissions:", collection)
        self.assertNotIn("run-id:", collection)
        self.assertNotIn("github-token:", collection)
        # When it runs: test_the_comparison_is_skipped_only_for_a_red_merge_group.
        # The GCE leg's records come from the GCE shard run, and only then.
        self.assertIn("        if: needs.gce.outputs.leg != 'gce'\n", collection)
        self.assertIn("        if: needs.gce.outputs.leg == 'gce'\n", collection)
        self.assertIn(
            "          name: gce-shard-records-${{ needs.gce.outputs.run_id }}\n",
            collection,
        )
        # The reruns' records replace the lost GCE shards' records.
        self.assertIn("          path: ${{ runner.temp }}/rerun-collected\n", job)
        after_rerun = (
            "        if: needs.gce.outputs.leg == 'gce'"
            " && needs.gce-rerun.result != 'skipped'\n"
        )
        self.assertEqual(job.count(after_rerun), 2)
        strict_job = job.split("  terminal-parity:\n", 1)[1]
        self.assertIn(
            "    needs: [changes, test, queue-pool, gce, gce-result, gce-rerun]\n",
            strict_job,
        )
        self.assertIn('"$RUNNER_TEMP"/collected/*/collected-ids.txt', job)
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
        # The verdict step only: the step after it fails a draft's run.
        script = textwrap.dedent(
            gate.split("        run: |\n", 1)[1].split("\n      - ", 1)[0]
        )
        jobs = (
            "plan",
            "test",
            "collection",
            "terminal-parity",
            "attachment-schema-isolated",
            "owned-session",
            "saml-multiworker",
            "migrated-database",
            "agentic-eval",
            "slim-smoke",
        )
        legs = [{"suite": "main", "name": "pytest", "group": n} for n in (1, 2)] + [
            {"suite": "metrics", "name": "metrics", "group": 1}
        ]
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
                            "shards": json.dumps({"include": legs if selected else []}),
                        },
                    },
                    "policy-self-test": {"result": "success"},
                    "update-safety": {"result": "success"},
                    "code-executor-base-pin": {"result": "skipped"},
                    # Routing off: the GCE watchdog, its result reader and the
                    # hosted rerun of preempted GCE shards skipped.
                    "gce": {"result": "skipped", "outputs": {}},
                    "gce-result": {"result": "skipped", "outputs": {}},
                    "gce-rerun": {"result": "skipped"},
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
            if selected:
                # A red merge group skips both comparisons: still red.
                red = json.loads(json.dumps(needs))
                red["test"]["result"] = "failure"
                red["collection"]["result"] = "skipped"
                red["terminal-parity"]["result"] = "skipped"
                self.assertFalse(passed(red))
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
            if not selected:
                continue
            for case, expected in self.shard_leg_cases(needs, legs):
                with self.subTest(case=case, internal=internal):
                    self.assertEqual(passed(case), expected, case)

    @staticmethod
    def shard_leg_cases(hosted, legs):
        """(needs, passes) for the GCE routing truth table: every planned shard
        needs exactly one leg that ran and succeeded."""
        keys = [f"{leg['suite']}/{leg['group']}" for leg in legs]

        def variant(test, gce, result, shards=None, rerun=None, again="skipped"):
            needs = json.loads(json.dumps(hosted))
            needs["test"] = {"result": test}
            needs["gce"] = gce
            needs["gce-result"] = (
                {"result": result, "outputs": {"shards": json.dumps(shards)}}
                if shards is not None
                else {"result": result, "outputs": {}}
            )
            if rerun is not None:
                rerun_legs = [
                    leg for leg in legs if f"{leg['suite']}/{leg['group']}" in rerun
                ]
                outputs = needs["gce-result"]["outputs"]
                outputs["rerun"] = json.dumps({"include": rerun_legs})
            needs["gce-rerun"] = {"result": again}
            return needs

        def watchdog(result, **outputs):
            return {"result": result, "outputs": outputs}

        def watched(leg, run="200"):
            attempt = "1" if run else ""
            return watchdog("success", leg=leg, run_id=run, run_attempt=attempt)

        every = dict.fromkeys(keys, "success")
        none = dict.fromkeys(keys, "none")
        one = {**none, keys[0]: "success"}
        pool, fallback = watched("gce"), watched("hosted")
        unfound = watched("hosted", run="")
        off = watchdog("skipped")
        cases = [
            # The pool ran every shard, and nothing ran hosted.
            (variant("skipped", pool, "success", every), True),
            # Fallback to hosted after the pool picked up nothing.
            (variant("success", fallback, "success", none), True),
            # Fallback with no GCE run at all (never dispatched or found).
            (variant("success", unfound, "skipped"), True),
            # Routing off: the hosted leg alone.
            (variant("success", off, "skipped"), True),
        ]
        # A GCE shard that ran (any verdict, or still running) after a
        # fallback: both legs ran it. Never a pass.
        for outcome in ("success", "failure", "running"):
            ran = {**none, keys[1]: outcome}
            cases.append((variant("success", fallback, "success", ran), False))
        # On the pool leg, any shard without a successful GCE verdict.
        for outcome in ("failure", "running", "none"):
            short = {**every, keys[2]: outcome}
            cases.append((variant("skipped", pool, "success", short), False))
        undecided = watchdog("success", leg="", run_id="")
        both = watchdog("success", leg="both", run_id="")
        missing = {k: every[k] for k in keys[:-1]}
        extra = {**every, "other/9": "success"}
        misread = {**every, keys[0]: "passed"}
        cases += [
            # A skipped GCE leg standing alone, and both legs skipped.
            (variant("skipped", off, "skipped"), False),
            (variant("skipped", fallback, "success", none), False),
            (variant("skipped", pool, "skipped"), False),
            # Both legs ran every shard.
            (variant("success", pool, "success", every), False),
            (variant("success", fallback, "success", one), False),
            # The hosted leg failed or was cancelled after a fallback.
            (variant("failure", fallback, "success", none), False),
            (variant("cancelled", fallback, "success", none), False),
            # A failed, cancelled or undecided watchdog.
            (variant("success", watchdog("failure"), "skipped"), False),
            (variant("success", watchdog("cancelled"), "skipped"), False),
            (variant("success", undecided, "skipped"), False),
            (variant("success", both, "skipped"), False),
            # The pool leg without a run, or with its run unread or misread.
            (variant("skipped", watched("gce", run=""), "skipped"), False),
            (variant("skipped", pool, "failure", every), False),
            (variant("skipped", pool, "cancelled"), False),
            (variant("skipped", pool, "success"), False),
            (variant("skipped", pool, "success", "not an object"), False),
            (variant("skipped", pool, "success", missing), False),
            (variant("skipped", pool, "success", extra), False),
            (variant("skipped", pool, "success", misread), False),
            # A found GCE run must be read to the end, even after a fallback.
            (variant("success", fallback, "skipped"), False),
            # Reading a run that was never found.
            (variant("success", unfound, "success", none), False),
        ]
        # Spot preemption: a shard whose GCE runner was proven lost passes
        # only through its hosted rerun, which lists exactly the preempted
        # shards and runs only when there is one.
        lost = {**every, keys[1]: "preempted"}
        failed = {**every, keys[1]: "failure"}
        preempted_after_fallback = {**none, keys[1]: "preempted"}
        cases += [
            (variant("skipped", pool, "success", lost, [keys[1]], "success"), True),
            (variant("skipped", pool, "success", lost, [keys[1]], "failure"), False),
            (variant("skipped", pool, "success", lost, [keys[1]], "cancelled"), False),
            (variant("skipped", pool, "success", lost, [keys[1]], "skipped"), False),
            (variant("skipped", pool, "success", lost, None, "skipped"), False),
            (variant("skipped", pool, "success", lost, [keys[0]], "success"), False),
            (variant("skipped", pool, "success", lost, keys[:2], "success"), False),
            # A rerun without a preempted shard, and a real GCE failure.
            (variant("skipped", pool, "success", every, [], "success"), False),
            (variant("skipped", pool, "success", failed, None, "skipped"), False),
            (variant("skipped", pool, "success", failed, [keys[1]], "success"), False),
            # Preempted after a fallback: the hosted leg ran it too.
            (variant("success", fallback, "success", preempted_after_fallback), False),
        ]
        return cases


# A small repository for the impact recorder: futureagi/ is pytest's rootdir.
IMPACT_FILES = {
    "futureagi/pytest.ini": "[pytest]\n",
    "futureagi/conftest.py": (
        "import pytest\n"
        "from app import boot\n\n"
        "boot.start()\n\n\n"
        "@pytest.fixture(scope='session')\n"
        "def shared():\n"
        "    from app import session_helper\n"
        "    return session_helper.make()\n"
    ),
    "futureagi/app/__init__.py": "VALUE = 1\n",
    "futureagi/app/boot.py": "def start():\n    return 1\n",
    "futureagi/app/session_helper.py": "def make():\n    return 2\n",
    "futureagi/app/logic.py": "def f():\n    return 3\n",
    "futureagi/app/data.json": "{}\n",
    "futureagi/app/fixtures/one.txt": "x\n",
    "futureagi/app/tests/test_a.py": (
        "import json, os, pathlib\n"
        "from app import logic\n\n"
        "HERE = pathlib.Path(__file__).parents[1]\n\n\n"
        "def test_a(shared):\n"
        "    assert logic.f() == 3\n"
        "    json.load(open(HERE / 'data.json'))\n"
        "    os.listdir(HERE / 'fixtures')\n"
    ),
    "futureagi/app/tests/test_b.py": (
        "import subprocess, sys\n\n\n"
        "def test_b():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n\n\n"
        "def test_b_fails():\n"
        "    assert False\n"
    ),
    "futureagi/other/views.py": (
        "from app.logic import f\n\n\n"
        "def view():\n    return f()\n\n\n"
        "def ping():\n    return 0\n"
    ),
    "futureagi/other/tests/test_c.py": (
        "from other import views\n\n\ndef test_c():\n    assert views.ping() == 0\n"
    ),
    "futureagi/third/tests/test_d.py": "def test_d():\n    pass\n",
}
A, B, C, D = (
    "futureagi/app/tests/test_a.py",
    "futureagi/app/tests/test_b.py",
    "futureagi/other/tests/test_c.py",
    "futureagi/third/tests/test_d.py",
)


@unittest.skipUnless(plugin, "run with the shard pytest installation")
class ImpactRecorderTest(unittest.TestCase):
    """--ci-impact-map from a pytest run, through merge_impact_map, to the arms."""

    def run_pytest(self, *args):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path, text in IMPACT_FILES.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text)
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "collected_ids", *args],
            cwd=root / "futureagi",
            env={
                **os.environ,
                "PYTHONPATH": str(CI),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTEST_ADDOPTS": "",
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        return root, result

    def record(self):
        root, result = self.run_pytest("--ci-impact-map=piece.json")
        piece = json.loads((root / "futureagi/piece.json").read_text())
        return root, result, piece

    def test_each_test_file_keeps_what_it_ran_read_and_listed(self):
        _root, result, piece = self.record()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("1 failed, 4 passed", result.stdout)
        paths = piece["paths"]

        def named(record):
            return {
                kind: {paths[i] for i in record[kind]}
                for kind in ("ran", "read", "listed")
            } | {"opaque": record["opaque"]}

        self.assertEqual(set(piece["tests"]), {A, B, C, D})
        a, b, c = (named(piece["tests"][key]) for key in (A, B, C))
        self.assertEqual(a["ran"], {"futureagi/app/logic.py", A})
        self.assertEqual(a["read"], {"futureagi/app/data.json"})
        self.assertEqual(a["listed"], {"futureagi/app/fixtures"})
        self.assertFalse(a["opaque"])
        self.assertTrue(b["opaque"])
        self.assertEqual(c["ran"], {C, "futureagi/other/views.py"})
        session = named(piece["session"])
        # The root conftest's import-time call, and the session fixture.
        self.assertLessEqual(
            {
                "futureagi/app/boot.py",
                "futureagi/app/session_helper.py",
                "futureagi/conftest.py",
            },
            session["ran"],
        )
        # Module bodies (app/__init__.py) never count as ran.
        every = set().union(session["ran"], *(x["ran"] for x in (a, b, c)))
        self.assertNotIn("futureagi/app/__init__.py", every)

    def test_without_the_option_nothing_is_recorded_and_outcomes_are_the_same(self):
        root, result = self.run_pytest()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("1 failed, 4 passed", result.stdout)
        self.assertFalse((root / "futureagi/piece.json").exists())

    def test_without_sys_monitoring_the_recorder_does_not_start(self):
        recorder = plugin.ImpactRecorder("piece.json", ROOT)
        with patch.object(plugin.sys, "monitoring", None):
            self.assertFalse(recorder.start())
        self.assertFalse(recorder.active)

    def test_a_hook_error_never_raises_and_is_reported_once(self):
        recorder = plugin.ImpactRecorder("piece.json", ROOT)
        recorder.active = True
        recorder.disable = None
        recorder._started(None, 0)
        recorder._audit("open", ())
        self.assertEqual(recorder.faults, 2)
        recorder.tool = recorder.TOOL_IDS[0]
        stderr = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            patch.object(plugin.sys, "monitoring", MagicMock()),
            patch.object(recorder, "write"),
        ):
            recorder.pytest_sessionfinish(None, 0)
        self.assertEqual(stderr.getvalue().count("ci-impact: 2 recorder errors"), 1)
        self.assertIn("AttributeError", stderr.getvalue())

    def test_a_relative_name_follows_the_current_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp).resolve()
            for name in ("a", "b"):
                (root / name).mkdir()
            recorder = plugin.ImpactRecorder("piece.json", root)
            for name in ("a", "b"):
                with contextlib.chdir(root / name):
                    self.assertEqual(recorder.relative("x.json"), f"{name}/x.json")
            self.assertEqual(recorder.relative("<frozen os>"), "")
            self.assertEqual(recorder.relative(str(root / ".venv/lib/m.py")), "")

    def test_the_merged_map_drives_arms_one_and_two(self):
        root, _result, piece = self.record()
        merger = load("merge_impact_map")
        impact = runpy.run_path(str(ROOT / ".github/scripts/ci_impact.py"))
        files = {path for path in IMPACT_FILES if path.endswith(".py")}
        document = merger.build(
            [piece],
            merger.importer_table(files, lambda path: (root / path).read_bytes()),
            "a" * 40,
            datetime.datetime(2026, 12, 8, tzinfo=datetime.UTC),
        )
        found = impact["Impact"](document)
        seconds = {A: 10.0, B: 10.0, C: 100.0, D: 100.0}

        def arm(number, *paths):
            return impact["select"](
                number,
                set(paths),
                {A, B, C, D},
                seconds,
                found,
                on_base=lambda path: True,
                changed_declaration=lambda path: True,
            )

        # Ran it: test_a. Opaque, on any backend Python change: test_b.
        logic = arm(1, "futureagi/app/logic.py")
        self.assertEqual(logic["skipped"], [C, D])
        self.assertEqual(logic["why"], {A: "executed", B: "opaque"})
        # Read it (and its app): test_a and test_b. Listed above it: test_a.
        self.assertEqual(arm(1, "futureagi/app/data.json")["skipped"], [C, D])
        self.assertEqual(arm(1, "futureagi/app/fixtures/two.txt")["why"][A], "read")
        # Ran before any test: every test runs.
        self.assertEqual(
            arm(1, "futureagi/app/boot.py")["full"],
            "session input: futureagi/app/boot.py",
        )
        # Arm 2: other/views.py imports app/logic.py, and test_c ran a
        # function in views.py (not in logic.py).
        self.assertEqual(
            document["importers"]["futureagi/app/logic.py"],
            [A, "futureagi/other/views.py"],
        )
        two = arm(2, "futureagi/app/logic.py")
        self.assertEqual(two["skipped"], [D])
        self.assertEqual(two["why"][C], "importer")


class HybridAndPerSuiteParityTest(unittest.TestCase):
    def _line(self, nodeid: str) -> str:
        digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:24]
        return f"{digest} {nodeid}"

    def _write_shard(
        self,
        root: pathlib.Path,
        suite: str,
        group: int,
        lines: list[str],
        *,
        shared_lines: list[str] | None = None,
        plan_sha: str | None = None,
    ) -> str:
        shard_dir = root / f"collected-ids-{suite}-{group}"
        shard_dir.mkdir(parents=True, exist_ok=True)
        record = shard_dir / "collected-ids.txt"
        record.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if shared_lines is not None:
            (shard_dir / "collected-ids-shared.txt").write_text(
                ("\n".join(shared_lines) + "\n") if shared_lines else "",
                encoding="utf-8",
            )
        if plan_sha is not None:
            (shard_dir / "shard-plan.sha256").write_text(
                plan_sha + "\n", encoding="utf-8"
            )
        return str(record)

    def test_per_suite_mode_b_main_plus_mode_a_metrics_passes_and_catches_overlaps(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            plan_sha = "a" * 64
            s1, s2 = self._line("heavy.py::test_1"), self._line("heavy.py::test_2")
            o1, o2 = self._line("a.py::test_1"), self._line("b.py::test_1")
            m1 = self._line("tracer/tests/test_metric_x.py::test_m")

            p_main_1 = self._write_shard(
                root, "main", 1, [s1, s2, o1], shared_lines=[s1, s2], plan_sha=plan_sha
            )
            p_main_2 = self._write_shard(
                root, "main", 2, [s1, s2, o2], shared_lines=[s1, s2], plan_sha=plan_sha
            )
            p_metrics_1 = self._write_shard(root, "metrics", 1, [m1])
            p_metrics_2 = self._write_shard(root, "metrics", 2, [m1])

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = checker.main(
                    [
                        "check_collected_ids.py",
                        "4",
                        p_main_1,
                        p_main_2,
                        p_metrics_1,
                        p_metrics_2,
                    ]
                )
            self.assertEqual(rc, 0, out.getvalue())

            # Duplicate owned test across Mode B shards fails closed.
            p_dup = self._write_shard(
                root, "main", 2, [s1, s2, o1], shared_lines=[s1, s2], plan_sha=plan_sha
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = checker.main(["check_collected_ids.py", "2", p_main_1, p_dup])
            self.assertEqual(rc, 1)
            self.assertIn("duplicate owned test", out.getvalue())

            # Mixed Mode A + Mode B within the same suite fails closed.
            (root / "collected-ids-main-2/shard-plan.sha256").unlink()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = checker.main(["check_collected_ids.py", "2", p_main_1, p_main_2])
            self.assertEqual(rc, 1)
            self.assertIn("mixed shard-plan", out.getvalue())

            # Cross-suite overlap fails closed.
            p_main_2 = self._write_shard(
                root, "main", 2, [s1, s2, m1], shared_lines=[s1, s2], plan_sha=plan_sha
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = checker.main(
                    [
                        "check_collected_ids.py",
                        "4",
                        p_main_1,
                        p_main_2,
                        p_metrics_1,
                        p_metrics_2,
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("Suites collected overlapping tests", out.getvalue())

    def test_verify_artifact_mode_b_returns_plan_identity_and_requires_inventory_on_every_shard(
        self,
    ):
        plan_sha = "b" * 64
        shared_bytes = b"shared-1\n"
        shared_sha = hashlib.sha256(shared_bytes).hexdigest()

        def make_zip(*, include_inventory: bool, group: int):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr(
                    "receipt.json", json.dumps({"group": group, "suite": "main"})
                )
                archive.writestr("terminal.jsonl", "[]\n")
                archive.writestr("collected-ids.txt", "shared-1\nowned-1\n")
                archive.writestr("shard-plan.sha256", plan_sha + "\n")
                archive.writestr("collected-ids-shared.txt", shared_bytes)
                if include_inventory:
                    archive.writestr("eligible.json", json.dumps([["h1", "t1", None]]))
                    archive.writestr("inventory-exit.txt", b"0\n")
            raw = buf.getvalue()
            return raw, {
                "id": group,
                "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
            }

        # Shard 2 in Mode B MUST carry eligible.json + inventory-exit.txt == 0.
        raw_ok, art_ok = make_zip(include_inventory=True, group=2)
        done_ok = subprocess.CompletedProcess([], 0, stdout=raw_ok, stderr=b"")
        with patch.object(checker.subprocess, "run", return_value=done_ok):
            receipt, _records, collection, inventory = checker.verify_artifact(
                art_ok, "repo"
            )
        self.assertEqual(receipt["group"], 2)
        self.assertEqual(collection, ("plan", plan_sha, shared_sha))
        self.assertEqual(inventory, [["h1", "t1", None]])

        raw_missing, art_missing = make_zip(include_inventory=False, group=2)
        done_missing = subprocess.CompletedProcess(
            [], 0, stdout=raw_missing, stderr=b""
        )
        with (
            patch.object(checker.subprocess, "run", return_value=done_missing),
            self.assertRaises((ValueError, KeyError)),
        ):
            checker.verify_artifact(art_missing, "repo")

    def test_verify_run_mode_b_concatenates_per_shard_inventories_and_rejects_mixed_modes(
        self,
    ):
        matrix = json.dumps(
            {
                "include": [
                    {"suite": "main", "name": "pytest", "group": 1},
                    {"suite": "main", "name": "pytest", "group": 2},
                    {"suite": "metrics", "name": "metrics", "group": 1},
                ]
            }
        )
        temp = self.enterContext(tempfile.TemporaryDirectory())
        env = {
            "RUNNER_TEMP": temp,
            "GITHUB_STEP_SUMMARY": str(pathlib.Path(temp) / "summary"),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_RUN_ID": "200",
            "GITHUB_REPOSITORY": "fixture/repo",
            "GITHUB_SHA": "d" * 40,
            "GITHUB_RUN_ATTEMPT": "1",
            "SHARDS": matrix,
        }
        common = {
            "sha": env["GITHUB_SHA"],
            "run": "200",
            "attempt": 1,
            "ee": "oss",
            "db": "schema",
            "durations": "0" * 64,
            "temporal": "1" * 64,
            "matrix": hashlib.sha256(matrix.encode()).hexdigest(),
        }
        jobs = [
            {
                "name": name,
                "run_attempt": 1,
                "conclusion": "success",
                "started_at": "2026-12-09T10:00:00Z",
                "completed_at": "2026-12-09T10:05:00Z",
            }
            for name in ("pytest shard 1", "pytest shard 2", "metrics shard 1")
        ]
        artifacts = [
            {
                "name": "collected-ids-main-1",
                "id": 1,
                "digest": "sha256:fixture",
                "created_at": "2026-12-09T10:04:00Z",
            },
            {
                "name": "collected-ids-main-2",
                "id": 2,
                "digest": "sha256:fixture",
                "created_at": "2026-12-09T10:04:00Z",
            },
            {
                "name": "collected-ids-metrics-1",
                "id": 3,
                "digest": "sha256:fixture",
                "created_at": "2026-12-09T10:04:00Z",
            },
        ]
        plan_col = ("plan", "a" * 64, "b" * 64)
        ok_phases = [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]
        by_id = {
            1: (
                {**common, "suite": "main", "group": 1},
                [
                    ["s1", "heavy.py::test_1", ok_phases],
                    ["o1", "a.py::test_1", ok_phases],
                ],
                plan_col,
                [
                    ["s1", "heavy.py::test_1", "pass"],
                    ["s2", "heavy.py::test_2", "pass"],
                    ["o1", "a.py::test_1", "pass"],
                ],
            ),
            2: (
                {**common, "suite": "main", "group": 2},
                [
                    ["s2", "heavy.py::test_2", ok_phases],
                    ["o2", "b.py::test_1", ok_phases],
                ],
                plan_col,
                [["o2", "b.py::test_1", "pass"]],
            ),
            3: (
                {**common, "suite": "metrics", "group": 1},
                [["m1", "tracer/tests/test_metric_x.py::test_m", ok_phases]],
                "c" * 64,
                [["m1", "tracer/tests/test_metric_x.py::test_m", "pass"]],
            ),
        }

        with (
            patch.dict(os.environ, env),
            patch.object(
                checker,
                "pages",
                side_effect=lambda _, field: jobs if field == "jobs" else artifacts,
            ),
            patch.object(
                checker, "verify_artifact", side_effect=lambda a, _r: by_id[a["id"]]
            ),
            patch.object(checker, "run_date", return_value=RULES_DAY),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            # Mode B main (2 shards) + Mode A metrics (1 shard) qualifies cleanly.
            checker.verify_run()

            # Mixed Mode A + Mode B inside main fails closed.
            mixed = {**by_id, 2: (by_id[2][0], by_id[2][1], "e" * 64, by_id[2][3])}
            with (
                patch.object(
                    checker, "verify_artifact", side_effect=lambda a, _r: mixed[a["id"]]
                ),
                self.assertRaisesRegex(
                    ValueError, "disagree on inputs or collection order"
                ),
            ):
                checker.verify_run()

            # Missing Mode B shard 2 inventory fails closed.
            missing_inv = {**by_id, 2: (by_id[2][0], by_id[2][1], plan_col, None)}
            with (
                patch.object(
                    checker,
                    "verify_artifact",
                    side_effect=lambda a, _r: missing_inv[a["id"]],
                ),
                self.assertRaisesRegex(ValueError, "expected 2 shard inventories"),
            ):
                checker.verify_run()


if __name__ == "__main__":
    unittest.main()
