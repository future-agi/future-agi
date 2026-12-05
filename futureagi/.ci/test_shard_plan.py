"""The shard plan: every test file in exactly one leg of every suite, heavy files split by test, and a plan no leg can misread."""

import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import re
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "futureagi/.ci/shard_plan.py"
SPEC = importlib.util.spec_from_file_location("shard_plan", SCRIPT)
shard_plan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shard_plan)

INI = """\
[pytest]
norecursedirs =
    .venv
    node_modules
python_files = test_*.py
addopts =
    -v
    --ignore=agentic_eval
"""
METRICS_CONFTEST = """\
import pytest

METRICS_SUITE_MODULES = ("test_derived_metric_*.py", "test_metric_*.py")
NOT_METRICS_SUITE_MODULES = ("test_metric_filters_comprehensive.py",)
"""
BUSY = "tracer/tests/test_metric_busy.py"
# A file the plan job cannot see: the private package's tests (checkout-ee).
PRIVATE = "ee/cloud/tests/test_private.py"
DURATIONS = {
    "app/tests/test_one.py::test_a": 10.0,
    "app/tests/test_one.py::test_b": 20.0,
    "app/tests/test_two.py::test_c": 30.0,
    f"{BUSY}::test_dense[3200]": 1230.0,
    f"{BUSY}::test_dense[1601]": 283.0,
    f"{BUSY}::test_small": 10.0,
    "tracer/tests/test_metric_small.py::test_x": 50.0,
    "tracer/tests/test_metric_filters_comprehensive.py::test_f": 5.0,
    "ee/tests/agentic_eval/test_eval.py::test_e": 7.0,
    "ee/tests/agentic_eval/test_eval.py::test_g": 9.0,
    f"{PRIVATE}::test_p": 4.0,
}
ON_DISK = [
    "app/tests/test_one.py",
    "app/tests/test_two.py",
    "app/tests/test_new.py",
    BUSY,
    "tracer/tests/test_metric_small.py",
    "tracer/tests/test_metric_filters_comprehensive.py",
    # Metrics and agentic-eval files without a time yet.
    "tracer/tests/test_derived_metric_a.py",
    "tracer/tests/test_metric_b.py",
    "ee/tests/agentic_eval/test_eval.py",
    "ee/tests/agentic_eval/test_other.py",
    *(f"app/tests/test_extra_{n:02d}.py" for n in range(30)),
]
NOT_COLLECTED = [
    "node_modules/pkg/test_vendored.py",
    "agentic_eval/test_top_level.py",
    "tests/stress/test_load.py",
]
UNKNOWN = "somewhere/else/test_unlisted.py"


def matrix(**splits):
    return {
        "include": [
            {"suite": suite, "splits": n, "group": group}
            for suite, n in splits.items()
            for group in range(1, n + 1)
        ]
    }


MATRIX = matrix(main=2, metrics=3, agentic_eval=2)


def digest(nodeid):
    return hashlib.sha256(nodeid.encode()).hexdigest()[:24]


def own_files(root, plan):
    """{(suite, leg): whole files of that suite on disk the leg collects}."""
    rule = shard_plan.metrics_rule(str(root))
    found = {}
    for suite, entry in plan["suites"].items():
        for leg in range(1, entry["splits"] + 1):
            found[suite, leg] = sorted(
                path
                for path, group in entry["files"].items()
                if group == leg
                and shard_plan.suite_of(path, rule) == suite
                and (pathlib.Path(root) / path).is_file()
            )
    return found


class Tree:
    def __init__(self, testcase):
        self.dir = tempfile.TemporaryDirectory(prefix="shard-plan-")
        testcase.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        (self.root / "pytest.ini").write_text(INI)
        conftest = self.root / "tracer/tests/conftest.py"
        conftest.parent.mkdir(parents=True)
        conftest.write_text(METRICS_CONFTEST)
        for path in ON_DISK + NOT_COLLECTED:
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("def test_example(): pass\n")
        self.durations = self.root / ".test_durations"
        self.durations.write_text(json.dumps(DURATIONS, indent=4, sort_keys=True))


class LeastLoadedTest(unittest.TestCase):
    def test_largest_first_onto_the_least_loaded_leg_ties_to_the_lower_leg(self):
        assigned, loads = shard_plan.least_loaded(
            [(1.0, "d"), (3.0, "c"), (5.0, "a"), (3.0, "b")], 2
        )
        # pytest-split's least_duration, on these units: a alone first, then
        # b and c (equal, so in key order) onto the lighter leg.
        self.assertEqual(assigned, {"a": 1, "b": 2, "c": 2, "d": 1})
        self.assertEqual(loads, [6.0, 6.0])
        self.assertEqual(shard_plan.least_loaded([(0.0, "x")], 3)[0], {"x": 1})


class FallbackLegTest(unittest.TestCase):
    def test_an_unlisted_file_has_one_leg_every_leg_computes_alike(self):
        paths = [f"pkg{n}/tests/test_{n}.py" for n in range(1000)]
        legs = [shard_plan.fallback_leg(path, 20) for path in paths]
        self.assertEqual(legs, [shard_plan.fallback_leg(path, 20) for path in paths])
        self.assertEqual(set(legs), set(range(1, 21)))
        self.assertEqual(shard_plan.fallback_leg("a/test_a.py", 1), 1)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tree = Tree(self)
        self.plan, self.loads = shard_plan.build(str(self.tree.root), MATRIX, DURATIONS)
        self.files = shard_plan.test_files(str(self.tree.root), DURATIONS)

    def test_the_files_are_those_on_disk_and_those_with_a_time(self):
        self.assertEqual(self.files, sorted({*ON_DISK, PRIVATE}))
        self.assertIn(PRIVATE, self.plan["suites"]["main"]["files"])

    def test_every_leg_collects_a_file_of_its_own_suite(self):
        for (suite, leg), paths in own_files(self.tree.root, self.plan).items():
            with self.subTest(suite=suite, leg=leg):
                self.assertTrue(paths)

    def test_suite_membership_follows_the_marking_conftests(self):
        rule = shard_plan.metrics_rule(str(self.tree.root))
        self.assertEqual(shard_plan.suite_of(BUSY, rule), "metrics")
        self.assertEqual(
            shard_plan.suite_of(
                "tracer/tests/test_metric_filters_comprehensive.py", rule
            ),
            "main",
        )
        self.assertEqual(
            shard_plan.suite_of("tracer/tests/sub/test_metric_x.py", rule), "main"
        )
        self.assertEqual(
            shard_plan.suite_of("ee/tests/agentic_eval/deep/test_e.py", rule),
            "agentic_eval",
        )
        self.assertEqual(shard_plan.suite_of("app/tests/test_one.py", rule), "main")

    def test_every_suite_gives_every_file_exactly_one_leg(self):
        for suite, entry in self.plan["suites"].items():
            legs = range(1, entry["splits"] + 1)
            for path in [*self.files, UNKNOWN]:
                with self.subTest(suite=suite, path=path):
                    collecting = [
                        g for g in legs if shard_plan.collects(entry, path, g)
                    ]
                    part = entry["split"].get(path)
                    if part is None:
                        self.assertEqual(len(collecting), 1)
                        self.assertEqual(
                            collecting, [shard_plan.leg_of(entry, path, "0" * 24)]
                        )
                    else:
                        self.assertEqual(collecting, part["legs"])
            # Every timed test has one leg, and that leg collects its file.
            for nodeid in DURATIONS:
                path = shard_plan.file_of(nodeid)
                leg = shard_plan.leg_of(entry, path, digest(nodeid))
                self.assertTrue(shard_plan.collects(entry, path, leg), (suite, nodeid))

    def test_a_file_heavier_than_a_fair_share_is_split_by_test(self):
        metrics = self.plan["suites"]["metrics"]
        self.assertEqual(list(metrics["split"]), [BUSY])
        part = metrics["split"][BUSY]
        long, shorter = (
            shard_plan.leg_of(metrics, BUSY, digest(f"{BUSY}::test_dense[{n}]"))
            for n in (3200, 1601)
        )
        self.assertNotEqual(long, shorter)
        # The longest test runs nearly alone: every other unit went to
        # lighter legs, but one small whole file of its suite, so that the
        # leg collects a test even when that id no longer exists.
        self.assertEqual(long, 1)
        beside = [p for p, g in metrics["files"].items() if g == long]
        self.assertEqual(len(beside), 1)
        self.assertEqual(own_files(self.tree.root, self.plan)["metrics", long], beside)
        self.assertAlmostEqual(
            self.loads["metrics"][long - 1], 1230.0 + 150.0 / len(self.files)
        )
        # A test of the file with no time (a new one, or an id too long to
        # keep a time) runs in its home leg: the least loaded leg with a part
        # of the file, not the longest leg. Only those legs collect it.
        loads = self.loads["metrics"]
        self.assertEqual(
            part["home"], min(part["legs"], key=lambda g: (loads[g - 1], g))
        )
        self.assertNotEqual(part["home"], long)
        self.assertEqual(loads[part["home"] - 1], min(loads))
        self.assertEqual(
            shard_plan.leg_of(metrics, BUSY, digest(f"{BUSY}::new")), part["home"]
        )
        self.assertEqual(part["legs"], sorted({long, shorter, *part["items"].values()}))

    def test_other_suites_weigh_a_file_by_its_import_only(self):
        main = self.plan["suites"]["main"]
        self.assertIn(BUSY, main["files"])
        # Main's own times dominate its plan; the 1230 s Metrics test does not.
        self.assertLess(max(self.loads["main"]), 200)
        self.assertIn(BUSY, self.plan["suites"]["agentic_eval"]["files"])

    def test_a_file_above_a_quarter_of_a_fair_share_is_split(self):
        # main: 219 s over 2 legs, so files above 27.4 s with two or more
        # timed tests are split; a file of one test cannot be.
        main = self.plan["suites"]["main"]
        self.assertEqual(list(main["split"]), ["app/tests/test_one.py"])
        self.assertIn("app/tests/test_two.py", main["files"])
        self.assertLess(max(self.loads["main"]) - min(self.loads["main"]), 34)

    def test_the_plan_is_deterministic_and_valid(self):
        again, _ = shard_plan.build(str(self.tree.root), MATRIX, DURATIONS)
        text = shard_plan.serialize(self.plan)
        self.assertEqual(text, shard_plan.serialize(again))
        self.assertEqual(shard_plan.validate(json.loads(text)), self.plan)

    def test_one_leg_takes_everything_and_splits_nothing(self):
        plan, _ = shard_plan.build(
            str(self.tree.root), matrix(main=1, metrics=1), DURATIONS
        )
        for entry in plan["suites"].values():
            self.assertEqual(entry["split"], {})
            self.assertEqual(set(entry["files"].values()), {1})

    def test_the_times_of_deleted_files_are_dropped(self):
        # The timings merge never forgets a test. A moved Metrics file heavier
        # than a leg's fair share would take a leg of its own, which would then
        # collect nothing: pytest exits 5 and the run is red until the timings
        # are edited by hand.
        moved = "tracer/tests/test_metric_moved.py"
        gone = "app/tests/test_gone.py"
        durations = {
            **DURATIONS,
            f"{moved}::test_dense[3200]": 5000.0,
            f"{gone}::test_z": 400.0,
        }
        self.assertEqual(
            shard_plan.live_durations(str(self.tree.root), durations), DURATIONS
        )
        plan, loads = shard_plan.build(str(self.tree.root), MATRIX, durations)
        self.assertEqual(plan, self.plan)
        self.assertEqual(loads, self.loads)
        for entry in plan["suites"].values():
            for path in (moved, gone):
                self.assertNotIn(path, entry["files"])
                self.assertNotIn(path, entry["split"])
        # The private package's time stays: its legs have the file.
        self.assertIn(
            f"{PRIVATE}::test_p",
            shard_plan.live_durations(str(self.tree.root), durations),
        )

    def test_a_renamed_test_of_a_file_on_disk_never_leaves_a_leg_empty(self):
        # The old id of a renamed test keeps its time, and the plan cannot
        # tell. It takes a leg alone, as a heavy test would; the leg still
        # collects one whole file of its suite.
        stale = f"{BUSY}::test_dense[9999]"
        durations = {**DURATIONS, stale: 5000.0}
        plan, _ = shard_plan.build(str(self.tree.root), MATRIX, durations)
        metrics = plan["suites"]["metrics"]
        leg = shard_plan.leg_of(metrics, BUSY, digest(stale))
        beside = [p for p, g in metrics["files"].items() if g == leg]
        # Without cover this leg would hold the stale id alone.
        self.assertEqual(len(beside), 1)
        self.assertEqual(beside, own_files(self.tree.root, plan)["metrics", leg])
        for (suite, group), paths in own_files(self.tree.root, plan).items():
            with self.subTest(suite=suite, leg=group):
                self.assertTrue(paths)
        self.assertEqual(
            shard_plan.validate(json.loads(shard_plan.serialize(plan))), plan
        )

    def test_a_suite_with_fewer_own_files_than_legs_has_no_plan(self):
        (self.tree.root / "ee/tests/agentic_eval/test_other.py").unlink()
        with self.assertRaisesRegex(ValueError, "agentic_eval: 1 test files"):
            shard_plan.build(str(self.tree.root), MATRIX, DURATIONS)
        # One leg needs one file.
        shard_plan.build(
            str(self.tree.root), matrix(main=2, metrics=3, agentic_eval=1), DURATIONS
        )

    def test_cover_moves_the_lightest_file_of_the_fullest_leg(self):
        # x is not a candidate (another suite's file): leg 2 still needs one.
        assigned = {("file", name): 1 for name in "abc"}
        assigned["file", "x"] = 2
        loads = [12.0, 50.0, 0.0]
        weight = {"a": 5.0, "b": 3.0, "c": 4.0, "x": 50.0}
        shard_plan.cover("s", 3, ["a", "b", "c"], assigned, loads, weight)
        # Leg 2 takes b (lightest of leg 1), leg 3 takes c (then lightest).
        self.assertEqual(
            {key[1]: leg for key, leg in assigned.items()},
            {"a": 1, "b": 2, "c": 3, "x": 2},
        )
        self.assertEqual(loads, [5.0, 53.0, 4.0])
        with self.assertRaisesRegex(
            ValueError, "s: 2 test files of its own on disk for 3 legs"
        ):
            shard_plan.cover("s", 3, ["a", "b"], dict(assigned), list(loads), weight)


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.tree = Tree(self)
        plan, _ = shard_plan.build(str(self.tree.root), MATRIX, DURATIONS)
        self.text = shard_plan.serialize(plan)

    def broken(self, change):
        plan = json.loads(self.text)
        change(plan)
        return plan

    def test_a_malformed_plan_is_refused(self):
        metrics = lambda plan: plan["suites"]["metrics"]  # noqa: E731
        part = lambda plan: metrics(plan)["split"][BUSY]  # noqa: E731
        self.assertEqual(part(json.loads(self.text))["legs"], [1, 2, 3])
        for name, change in {
            "not an object": None,
            "schema": lambda p: p.update(schema=2),
            "no suites": lambda p: p.update(suites={}),
            "unknown suite": lambda p: p["suites"].update(other=metrics(p)),
            "leg count": lambda p: metrics(p).update(splits=0),
            "bool leg count": lambda p: metrics(p).update(splits=True),
            "leg out of range": lambda p: metrics(p)["files"].update(
                {"a/test_a.py": 4}
            ),
            "bool leg": lambda p: metrics(p)["files"].update({"a/test_a.py": True}),
            "empty path": lambda p: metrics(p)["files"].update({"": 1}),
            "split and whole": lambda p: metrics(p)["files"].update({BUSY: 1}),
            "home outside legs": lambda p: part(p).update(home=3, legs=[1, 2]),
            "legs unsorted": lambda p: part(p).update(
                legs=list(reversed(part(p)["legs"]))
            ),
            "item key": lambda p: part(p)["items"].update({"x" * 24: 1}),
            # Its items run in legs 1, 2 and 3; leg 1 alone cannot collect them.
            "item outside legs": lambda p: part(p).update(home=1, legs=[1]),
        }.items():
            with self.subTest(name), self.assertRaises(ValueError):
                plan = [] if change is None else self.broken(change)
                shard_plan.validate(plan)

    def test_a_leg_of_another_matrix_is_refused(self):
        plan = json.loads(self.text)
        self.assertEqual(shard_plan.suite_plan(plan, "metrics", 3)["splits"], 3)
        with self.assertRaisesRegex(ValueError, "3 legs for metrics, the matrix 20"):
            shard_plan.suite_plan(plan, "metrics", 20)
        with self.assertRaisesRegex(ValueError, "no suite"):
            shard_plan.suite_plan({"suites": {}}, "main")

    def test_the_matrix_must_number_each_suite_s_legs_once(self):
        for bad in (
            {},
            {"include": []},
            {"include": [{"suite": "other", "splits": 1, "group": 1}]},
            {"include": [{"suite": "main", "splits": 2, "group": 1}]},
            {
                "include": [
                    {"suite": "main", "splits": 2, "group": 1},
                    {"suite": "main", "splits": 3, "group": 2},
                ]
            },
        ):
            with self.subTest(matrix=bad), self.assertRaises(ValueError):
                shard_plan.matrix_splits(bad)

    def test_a_conftest_without_the_metrics_list_stops_the_plan(self):
        (self.tree.root / "tracer/tests/conftest.py").write_text("import pytest\n")
        with self.assertRaisesRegex(ValueError, "METRICS_SUITE_MODULES"):
            shard_plan.metrics_rule(str(self.tree.root))


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.tree = Tree(self)
        self.out = self.tree.root / "out/shard-plan.json"

    def run_plan(self, durations, shards=MATRIX):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = shard_plan.main(
                [
                    "plan",
                    str(self.tree.root),
                    json.dumps(shards),
                    str(durations),
                    str(self.out),
                ]
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def test_it_writes_the_plan_and_says_what_it_planned(self):
        code, out, _ = self.run_plan(self.tree.durations)
        self.assertEqual(code, 0)
        plan, _ = shard_plan.build(str(self.tree.root), MATRIX, DURATIONS)
        self.assertEqual(self.out.read_text(), shard_plan.serialize(plan))
        self.assertIn("metrics: 3 legs,", out)
        self.assertIn("1 split by test", out)

    def test_a_failure_writes_nothing_and_exits_one(self):
        for durations in ('{"a::one": "fast"}', "[]", "{"):
            with self.subTest(durations=durations):
                self.tree.durations.write_text(durations)
                code, _, err = self.run_plan(self.tree.durations)
                self.assertEqual(code, 1)
                self.assertIn("shard plan: ", err)
                self.assertFalse(self.out.exists())
        self.tree.durations.write_text(json.dumps(DURATIONS))
        code, _, _ = self.run_plan(self.tree.durations, {"include": [{"suite": "x"}]})
        self.assertEqual(code, 1)
        self.assertFalse(self.out.exists())

    def test_usage(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(shard_plan.main(["plan"]), 2)


class RepositoryTest(unittest.TestCase):
    """The plan of this checkout, from the committed timings, as the plan job makes it."""

    def test_the_real_conftest_names_the_metrics_modules(self):
        patterns, excluded = shard_plan.metrics_rule(str(ROOT / "futureagi"))
        self.assertIn("test_metric_*.py", patterns)
        self.assertIn("test_metric_filters_comprehensive.py", excluded)

    def test_the_committed_timings_plan_a_valid_partition(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text()
        splits = {
            suite: int(re.search(rf'^  {name}: "(\d+)"$', workflow, re.M).group(1))
            for suite, name in (
                ("main", "SPLITS"),
                ("metrics", "METRICS_SPLITS"),
                ("agentic_eval", "AGENTIC_EVAL_SPLITS"),
            )
        }
        # The committed bytes, not the working copy: the plan job may have
        # restored another run's cached timings over it before this test runs.
        # A plan that fails on those cached bytes takes the workflow's
        # documented no-plan fallback instead of turning this run red.
        with tempfile.TemporaryDirectory() as tmp:
            committed = pathlib.Path(tmp) / "test_durations"
            committed.write_bytes(
                subprocess.run(
                    ["git", "-C", str(ROOT), "show", "HEAD:futureagi/.test_durations"],
                    check=True,
                    capture_output=True,
                ).stdout
            )
            durations = shard_plan.read_durations(committed)
        plan, _ = shard_plan.build(str(ROOT / "futureagi"), matrix(**splits), durations)
        plan = shard_plan.validate(json.loads(shard_plan.serialize(plan)))
        for (suite, leg), paths in own_files(ROOT / "futureagi", plan).items():
            self.assertTrue(paths, (suite, leg))
        for suite, entry in plan["suites"].items():
            self.assertEqual(entry["splits"], splits[suite])
            for nodeid in durations:
                path = shard_plan.file_of(nodeid)
                leg = shard_plan.leg_of(entry, path, digest(nodeid))
                self.assertIn(leg, range(1, entry["splits"] + 1))
                self.assertTrue(shard_plan.collects(entry, path, leg), (suite, nodeid))


if __name__ == "__main__":
    unittest.main()
