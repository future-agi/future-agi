"""The impact-log selection arms, on constructed maps and a Git fixture."""

import contextlib
import datetime
import hashlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
impact = runpy.run_path(str(SCRIPTS / "ci_impact.py"))
select = impact["select"]
Impact = impact["Impact"]
declaration_changed = impact["declaration_changed"]
GIT = shutil.which("git")
SHA = "a" * 40
NOW = datetime.datetime(2026, 12, 8, 12, tzinfo=datetime.timezone.utc)

T = "futureagi/app/tests/"
CHEAP = T + "test_cheap.py"
SLOW = T + "test_slow.py"
OTHER = "futureagi/other/tests/test_other.py"
LOGIC = "futureagi/app/logic.py"
MAIN = {CHEAP, SLOW, OTHER}
SECONDS = {CHEAP: 1.0, SLOW: 300.0, OTHER: 400.0}


def a_map(**fields):
    """A merged map document (merge_impact_map.py's shape) over three test files."""
    tests = sorted(MAIN)
    number = {test: tests.index(test) for test in tests}
    document = {
        "version": 1,
        "sha": SHA,
        "built_at": NOW.isoformat(),
        "tests": tests,
        "opaque": [],
        "ran": {},
        "read": {},
        "listed": {},
        "session": {"ran": [], "read": [], "listed": []},
        "importers": {},
    }
    for key, value in fields.items():
        if key in ("ran", "read", "listed"):
            value = {path: [number[t] for t in found] for path, found in value.items()}
        elif key == "opaque":
            value = [number[t] for t in value]
        document[key] = value
    return document


def arm(number, paths, document=None, on_base=True, declaration=False, main=MAIN, seconds=SECONDS):
    return select(
        number,
        set(paths),
        set(main),
        dict(seconds),
        None if document is None else Impact(document),
        on_base=lambda path: on_base,
        changed_declaration=lambda path: declaration,
    )


class ArmZeroTest(unittest.TestCase):
    def test_cheap_core_and_changed_tests_run_and_the_rest_is_skipped(self):
        result = arm(0, [SLOW])
        self.assertIsNone(result["full"])
        self.assertEqual(result["skipped"], [OTHER])
        self.assertEqual(result["why"], {SLOW: "changed test"})
        self.assertEqual(result["rules"], {"cheap": 1, "changed test": 1})
        self.assertEqual(result["selected_seconds"], 301.0)
        self.assertEqual(result["main_seconds"], 701.0)

    def test_a_source_change_alone_selects_only_the_cheap_core(self):
        result = arm(0, [LOGIC])
        self.assertEqual(result["skipped"], [SLOW, OTHER])

    def test_a_test_file_the_timings_do_not_know_runs(self):
        new = T + "test_new.py"
        result = arm(0, [LOGIC], main=MAIN | {new})
        self.assertNotIn(new, result["skipped"])
        self.assertEqual(result["rules"]["untimed"], 1)

    def test_a_conftest_below_the_root_selects_its_directory(self):
        result = arm(0, ["futureagi/app/tests/conftest.py"])
        self.assertEqual(result["skipped"], [OTHER])
        self.assertEqual(result["why"][SLOW], "conftest")

    def test_the_global_inputs_are_ci_scopes_plus_this_file(self):
        scope = runpy.run_path(str(SCRIPTS / "ci_scope.py"))
        self.assertEqual(
            impact["GLOBAL_INPUTS"],
            scope["GLOBAL_INPUTS"] + (".github/scripts/ci_impact.py",),
        )
        self.assertEqual(
            scope["METRICS_INPUTS"][-len(scope["GLOBAL_INPUTS"]) :],
            scope["GLOBAL_INPUTS"],
        )
        # The impact-log job runs both base blobs from one directory under -I.
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("ci_impact.py", "ci_scope.py"):
                shutil.copy(SCRIPTS / name, Path(tmp) / name)
            subprocess.run(
                [sys.executable, "-I", str(Path(tmp) / "ci_impact.py"), "--help"],
                cwd=tmp,
                capture_output=True,
                check=True,
            )

    def test_global_inputs_migrations_and_the_trajectdb_schema_run_everything(self):
        for path, reason in (
            ("futureagi/tfc/settings/base.py", "global input"),
            ("futureagi/uv.lock", "global input"),
            ("futureagi/requirements-dev.txt", "global input"),
            ("futureagi/.ci/collected_ids.py", "global input"),
            (".github/scripts/ci_impact.py", "global input"),
            ("futureagi/conftest.py", "global input"),
            ("futureagi/app/migrations/0002_x.py", "migration"),
            ("futureagi/tracer/services/trajectdb/schema/t.sql", "TrajectDB schema"),
            ("futureagi/docker-compose.test.yml", "global input"),
        ):
            with self.subTest(path):
                result = arm(0, [LOGIC, path])
                self.assertEqual(result["full"], f"{reason}: {path}")
                self.assertEqual(result["skipped"], [])
                self.assertEqual(result["selected_seconds"], result["main_seconds"])

    def test_sixty_percent_of_the_main_suite_runs_all_of_it(self):
        self.assertIsNone(arm(0, [SLOW])["full"])  # 301 of 701 s
        result = arm(0, [SLOW, OTHER])  # 701 of 701 s
        self.assertEqual(result["full"], "selected 100% of the main suite")
        self.assertEqual(result["skipped"], [])


class ArmOneTest(unittest.TestCase):
    def test_without_a_map_arms_one_and_two_run_everything(self):
        for number in (1, 2):
            self.assertEqual(arm(number, [LOGIC])["full"], "no usable map")

    def test_the_test_files_that_ran_a_changed_file_are_selected(self):
        document = a_map(ran={LOGIC: [OTHER]})
        self.assertEqual(arm(0, [LOGIC], document)["skipped"], [SLOW, OTHER])
        result = arm(1, [LOGIC], document)
        self.assertEqual(result["skipped"], [SLOW])
        self.assertEqual(result["why"], {OTHER: "executed"})

    def test_a_read_or_a_listing_above_a_changed_data_file_selects_and_widens_to_the_area(self):
        data = "futureagi/other/fixtures/case.json"
        for document in (
            a_map(read={data: [OTHER]}),
            a_map(listed={"futureagi/other/fixtures": [OTHER]}),
        ):
            result = arm(1, [data], document)
            self.assertEqual(result["skipped"], [SLOW])
            self.assertEqual(result["why"], {OTHER: "read"})
        # A file outside futureagi/ selects its readers, not their area.
        outside = "api_contracts/x.json"
        result = arm(1, [outside], a_map(read={outside: [SLOW]}))
        self.assertEqual(result["why"], {SLOW: "read"})

    def test_a_read_area_covers_the_readers_whole_app(self):
        data = "futureagi/app/data.yaml"
        sibling = T + "test_sibling.py"
        main = MAIN | {sibling}
        seconds = {**SECONDS, sibling: 50.0}
        document = a_map(read={data: [SLOW]})
        document["tests"].append(sibling)  # known to the map, ran nothing
        result = arm(1, [data], document, main=main, seconds=seconds)
        self.assertEqual(result["why"], {SLOW: "read", sibling: "read area"})

    def test_opaque_test_files_run_on_any_backend_python_change(self):
        document = a_map(opaque=[OTHER])
        self.assertEqual(arm(1, [LOGIC], document, on_base=False)["why"], {OTHER: "opaque"})
        self.assertEqual(arm(1, ["docs/readme/x.md"], document)["why"], {})

    def test_an_unmapped_source_on_the_base_selects_its_area(self):
        result = arm(1, [LOGIC], a_map(), on_base=True)
        self.assertEqual(result["why"], {SLOW: "unmapped source"})
        # A file the pull request adds selects nothing, unless it registers.
        self.assertEqual(arm(1, [LOGIC], a_map(), on_base=False)["why"], {})
        urls = "futureagi/app/urls.py"
        self.assertEqual(arm(1, [urls], a_map(), on_base=False)["why"], {SLOW: "registration"})

    def test_an_unmapped_source_outside_every_app_runs_everything(self):
        manage = "futureagi/manage.py"
        self.assertEqual(
            arm(1, [manage], a_map(), on_base=True)["full"],
            f"unmapped source outside an app: {manage}",
        )
        self.assertIsNone(arm(1, [manage], a_map(), on_base=False)["full"])

    def test_ee_apps_are_their_own_areas(self):
        self.assertEqual(impact["area"]("futureagi/ee/usage/x.py"), "futureagi/ee/usage/")
        self.assertEqual(impact["area"]("futureagi/tracer/a/b.py"), "futureagi/tracer/")
        self.assertIsNone(impact["area"]("futureagi/manage.py"))
        self.assertIsNone(impact["area"]("frontend/src/x.ts"))

    def test_a_path_the_map_saw_outside_every_test_runs_everything(self):
        document = a_map(session={"ran": [LOGIC], "read": [], "listed": ["futureagi/app/fixtures"]})
        self.assertEqual(arm(1, [LOGIC], document)["full"], f"session input: {LOGIC}")
        listed = arm(2, ["futureagi/app/fixtures/a.json"], document)
        self.assertEqual(listed["full"], "session listing: futureagi/app/fixtures")
        self.assertIsNone(arm(0, [LOGIC], document)["full"])

    def test_a_test_file_the_map_does_not_know_runs(self):
        document = a_map()
        document["tests"].remove(OTHER)
        document["tests"].sort()
        self.assertNotIn(OTHER, arm(1, ["docs/readme/x.md"], document)["skipped"])


class ArmTwoTest(unittest.TestCase):
    def test_a_declaration_edit_adds_the_tests_that_ran_its_importers(self):
        caller = "futureagi/other/views.py"
        document = a_map(ran={caller: [OTHER], LOGIC: [CHEAP]}, importers={LOGIC: [caller]})
        self.assertEqual(arm(1, [LOGIC], document, declaration=True)["skipped"], [SLOW, OTHER])
        self.assertEqual(arm(2, [LOGIC], document, declaration=False)["skipped"], [SLOW, OTHER])
        result = arm(2, [LOGIC], document, declaration=True)
        self.assertEqual(result["skipped"], [SLOW])
        self.assertEqual(result["why"], {OTHER: "importer"})

    def test_a_registration_edit_selects_its_area(self):
        urls = "futureagi/app/urls.py"
        document = a_map(ran={urls: [CHEAP]})
        self.assertEqual(arm(1, [urls], document, declaration=True)["why"], {})
        self.assertEqual(arm(2, [urls], document, declaration=True)["why"], {SLOW: "registration"})


class DeclarationTest(unittest.TestCase):
    BASE = (
        '"""Doc."""\nimport os\nLIMIT = 3\n\n'
        "@register\ndef f(x=1):\n    return x\n\n"
        "class C(Base):\n    field = 1\n\n    def m(self):\n        return 2\n"
    )

    def changed(self, before, after):
        return declaration_changed(before.encode(), after.encode())

    def test_function_bodies_imports_docstrings_and_new_definitions_are_not_declarations(self):
        for after in (
            self.BASE.replace("return x", "return x + 1"),
            self.BASE.replace("return 2", "return 3"),
            self.BASE.replace("import os", "import os\nimport re"),
            self.BASE.replace('"""Doc."""', '"""Other doc."""'),
            self.BASE + "\ndef g():\n    pass\n",
            self.BASE.replace("LIMIT = 3", "\n\nLIMIT = 3"),
        ):
            with self.subTest(after):
                self.assertFalse(self.changed(self.BASE, after))

    def test_module_and_class_statements_headers_decorators_and_defaults_are(self):
        for after in (
            self.BASE.replace("LIMIT = 3", "LIMIT = 4"),
            self.BASE.replace("field = 1", "field = 2"),
            self.BASE.replace("class C(Base)", "class C(Other)"),
            self.BASE.replace("@register\n", ""),
            self.BASE.replace("x=1", "x=2"),
            self.BASE.replace("def f(x=1):\n    return x\n", ""),
        ):
            with self.subTest(after):
                self.assertTrue(self.changed(self.BASE, after))

    def test_added_deleted_and_unparsable_files(self):
        self.assertFalse(declaration_changed(None, b"X = 1\n"))
        self.assertTrue(declaration_changed(b"X = 1\n", None))
        self.assertTrue(declaration_changed(b"X = 1\n", b"def (:\n"))


def zipped(document):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("impact-map.json", json.dumps(document))
    raw = buffer.getvalue()
    return raw, "sha256:" + hashlib.sha256(raw).hexdigest()


class FetchMapTest(unittest.TestCase):
    REPO = "future-agi/future-agi"

    def api(self, runs, archives):
        calls = []
        listing = [
            {"id": 10 + n, "name": "test-impact-map", "expired": False, "created_at": f"2026-12-08T0{n}:00:00Z",
             "size_in_bytes": 1, "digest": archives[n][1], "workflow_run": {"id": run["id"]}}
            for n, run in enumerate(runs)
        ]

        def call(endpoint):
            calls.append(endpoint)
            if "/artifacts?name=" in endpoint:
                return json.dumps({"artifacts": listing}).encode()
            if "/runs/" in endpoint:
                return json.dumps(next(r for r in runs if endpoint.endswith(f"/runs/{r['id']}"))).encode()
            number = int(endpoint.split("/artifacts/")[1].split("/")[0]) - 10
            return archives[number][0]

        return call, calls

    def run_of(self, number, **fields):
        return {"id": number, "event": "push", "head_branch": "dev", "head_sha": SHA,
                "path": ".github/workflows/backend-ci.yml",
                "repository": {"full_name": self.REPO}, "head_repository": {"full_name": self.REPO}, **fields}

    def fetch(self, runs, archives, ancestor=lambda sha, tested: True, now=NOW):
        api, calls = self.api(runs, archives)
        return impact["fetch_map"](api, self.REPO, "b" * 40, now, ancestor), calls

    def test_the_newest_dev_push_map_is_used(self):
        archive = zipped(a_map())
        (found, run), calls = self.fetch([self.run_of(1)], [archive])
        self.assertEqual((found.sha, run), (SHA, 1))
        self.assertEqual(len(calls), 3)

    def test_a_pull_request_run_s_artifact_of_the_same_name_is_never_used(self):
        archive = zipped(a_map())
        for fields in ({"event": "pull_request"}, {"head_branch": "feature"},
                       {"path": ".github/workflows/other.yml"},
                       {"head_repository": {"full_name": "fork/future-agi"}}):
            with self.subTest(fields), self.assertRaises(impact["MapError"]):
                self.fetch([self.run_of(1, **fields)], [archive])
        # The newest is a pull request's; the older dev push's map is used.
        (found, run), _ = self.fetch(
            [self.run_of(1), self.run_of(2, event="pull_request")], [archive, archive]
        )
        self.assertEqual(run, 1)

    def test_a_stale_altered_or_unrelated_map_is_refused(self):
        archive = zipped(a_map())
        cases = (
            dict(now=NOW + datetime.timedelta(hours=25)),
            dict(ancestor=lambda sha, tested: False),
        )
        for case in cases:
            with self.subTest(case), self.assertRaises(impact["MapError"]):
                self.fetch([self.run_of(1)], [archive], **case)
        with self.assertRaises(impact["MapError"]):
            self.fetch([self.run_of(1)], [(archive[0], "sha256:" + "0" * 64)])
        with self.assertRaises(impact["MapError"]):
            self.fetch([self.run_of(1, head_sha="c" * 40)], [archive])


@unittest.skipUnless(GIT, "needs git")
class LogTest(unittest.TestCase):
    """log() on a Git fixture: changed paths, receipts, timings and the map."""

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "c")
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.email", "ci@example.com")
        self.git("config", "user.name", "ci")
        self.enterContext(contextlib.chdir(self.repo))

    def receipts(self, failing, retry):
        receipts = self.repo.parent / f"{self.repo.name}-receipts"
        self.addCleanup(shutil.rmtree, receipts, True)
        shard = receipts / "collected-ids-main-1"
        shard.mkdir(parents=True)
        labels = [test.removeprefix("futureagi/") + "::test_x" for test in sorted(MAIN)]
        (shard / "eligible.json").write_text(json.dumps([[f"k{n}", label, "pass"] for n, label in enumerate(labels)]))
        rows = []
        for n, label in enumerate(labels):
            status = "failed" if label.startswith(failing) else "passed"
            rows.append([f"k{n}", label, [["setup", "passed"], ["call", status], ["teardown", "passed"]]])
        (shard / "terminal.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        if retry is not None:
            again = [r for r in rows if r[2][1][1] == "failed"]
            for row in again:
                row[2][1][1] = retry
            (shard / "terminal-retry.jsonl").write_text("".join(json.dumps(r) + "\n" for r in again))
        return receipts

    def test_each_arm_logs_its_skips_and_the_failing_tests_it_would_skip(self):
        base = self.commit({LOGIC: "def f():\n    return 1\n", OTHER: "", SLOW: "", CHEAP: ""})
        head = self.commit({LOGIC: "def f():\n    return 2\n"})
        self.git("checkout", "-q", "-b", "merge", base)
        tested = self.commit({LOGIC: "def f():\n    return 2\n"})
        scope = {"diff_base": base, "diff_head": head, "policy_base": base, "tested_commit": tested}
        timings = {test.removeprefix("futureagi/") + "::test_x": s for test, s in SECONDS.items()}
        document = a_map(ran={LOGIC: [OTHER]})
        archive = zipped(document)
        run = {"id": 7, "event": "push", "head_branch": "dev", "head_sha": SHA,
               "path": ".github/workflows/backend-ci.yml",
               "repository": {"full_name": "o/r"}, "head_repository": {"full_name": "o/r"}}

        def api(endpoint):
            if "?name=" in endpoint:
                return json.dumps({"artifacts": [{"id": 1, "name": "test-impact-map", "expired": False,
                    "created_at": "x", "size_in_bytes": 1, "digest": archive[1], "workflow_run": {"id": 7}}]}).encode()
            if endpoint.endswith("/runs/7"):
                return json.dumps(run).encode()
            return archive[0]

        record = impact["log"](
            scope, timings, self.receipts("other/", "failed"), {"repository": "o/r"},
            api=api, ancestor=lambda sha, tested: True, now=NOW,
        )
        self.assertEqual(record["paths"], [LOGIC])
        self.assertEqual(record["map"], {"sha": SHA, "built_at": NOW.isoformat(), "run": 7})
        self.assertEqual(record["failures"], [{"group": 1, "id": "other/tests/test_other.py::test_x", "file": OTHER, "retry": "failed"}])
        zero, one, two = record["arms"]
        # Arm 0 skips the failing file: an escape. Arm 1 ran it (the map).
        self.assertEqual(zero["skipped"], [SLOW, OTHER])
        self.assertEqual([f["file"] for f in zero["would_skip_failures"]], [OTHER])
        self.assertEqual(one["skipped"], [SLOW])
        self.assertEqual(one["would_skip_failures"], [])
        self.assertEqual(two["skipped"], [SLOW])
        text = impact["summary"](record)
        self.assertIn("| 0 | selected | 0.0 of 11.7 | 2 | 1 (1) |", text)
        self.assertIn("| 1 | selected | 6.7 of 11.7 | 1 | 0 (0) |", text)

    def test_retry_outcomes_and_an_unknown_diff(self):
        receipts = self.receipts("other/", "passed")
        self.assertEqual([f["retry"] for f in impact["failures"](receipts)], ["passed"])
        record = impact["log"]({"diff_base": None, "tested_commit": "b" * 40}, {}, receipts, {"repository": "o/r"},
                               api=lambda endpoint: (_ for _ in ()).throw(OSError()), now=NOW)
        self.assertIsNone(record["paths"])
        self.assertEqual([a["full"] for a in record["arms"]], ["impact unknown"] * 3)
        self.assertEqual(record["map"], {"error": "OSError"})

    def test_main_never_fails_the_job(self):
        out = io.StringIO()
        env = {"GITHUB_REPOSITORY": "o/r", "SCOPE": "{not json"}
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict(os.environ, env):
            code = impact["main"](["log", "--timings", "missing", "--receipts", "missing", "--out", "x.json"])
        self.assertEqual(code, 0)
        self.assertIn("::warning title=Impact log::no record", out.getvalue())

    def test_main_inventory_unions_disjoint_main_shards_and_rejects_missing(self):
        receipts = self.repo.parent / f"{self.repo.name}-disjoint-receipts"
        self.addCleanup(shutil.rmtree, receipts, True)
        receipts.mkdir(parents=True)
        with self.assertRaises(FileNotFoundError):
            impact["main_inventory"](receipts)

        for group, files in ((1, [CHEAP]), (2, [OTHER]), (3, [SLOW])):
            shard = receipts / f"collected-ids-main-{group}"
            shard.mkdir()
            rows = [[f"k{group}", f.removeprefix("futureagi/") + "::test_x", "pass"] for f in files]
            (shard / "eligible.json").write_text(json.dumps(rows), encoding="utf-8")

        self.assertEqual(impact["main_inventory"](receipts), {CHEAP, OTHER, SLOW})


def shard_log(*lines):
    return "".join(f"2026-12-07T20:34:14.4738403Z {line}\n" for line in lines)


class ConfirmedFailuresTest(unittest.TestCase):
    confirmed = staticmethod(impact["confirmed_failures"])

    def test_after_a_retry_only_what_failed_again_counts(self):
        log = shard_log(
            "\x1b[36;1m  echo \"::group::Retry of $failed failed test(s)\"\x1b[0m",
            "=========================== short test summary info ============================",
            "FAILED app/tests/test_a.py::test_one - assert False",
            "FAILED app/tests/test_b.py::TestX::test_two[a b] - KeyError: 'x'",
            "== 2 failed, 40 passed in 9.1s ==",
            "##[group]Retry of 2 failed test(s)",
            "FAILED app/tests/test_b.py::TestX::test_two[a b] - KeyError: 'x'",
            "== 1 failed, 1 passed in 1.0s ==",
            "##[endgroup]",
            "FAILED app/tests/test_c.py::not_from_this_step - after the group",
        )
        self.assertEqual(self.confirmed(log), ["app/tests/test_b.py::TestX::test_two[a b]"])

    def test_a_retry_that_passed_confirms_nothing(self):
        log = shard_log(
            "FAILED app/tests/test_a.py::test_one - assert False",
            "##[group]Retry of 1 failed test(s)",
            "== 1 passed in 1.0s ==",
            "##[endgroup]",
        )
        self.assertEqual(self.confirmed(log), [])

    def test_without_a_retry_the_first_pass_counts_errors_included(self):
        failures = [f"FAILED app/tests/test_a.py::test_{n} - x" for n in range(11)]
        log = shard_log(*failures, "ERROR app/tests/test_e.py::test_setup - RuntimeError", "ERROR app/tests/test_broken.py - SyntaxError")
        found = self.confirmed(log)
        self.assertEqual(len(found), 13)
        self.assertIn("app/tests/test_broken.py", found)
        self.assertEqual(self.confirmed(shard_log("Timeout (0:10:00)!", "Thread 0x1")), [])


class BaseRedTest(unittest.TestCase):
    def run_of(self, pr, hour, paths, failing=("t.py::x",)):
        return {"pr": pr, "created_at": f"2026-12-07T{hour:02d}:00:00Z", "paths": paths, "failing": list(failing)}

    def test_a_test_red_on_two_unrelated_pull_requests_is_not_their_fault(self):
        red = impact["base_red"]
        self.assertEqual(red([self.run_of(1, 1, ["a.py"]), self.run_of(2, 6, ["b.py"])]), {"t.py::x"})
        # A shared changed file, more than 6 h apart, or one pull request twice.
        self.assertEqual(red([self.run_of(1, 1, ["a.py"]), self.run_of(2, 6, ["a.py", "b.py"])]), set())
        self.assertEqual(red([self.run_of(1, 1, ["a.py"]), self.run_of(2, 8, ["b.py"])]), set())
        self.assertEqual(red([self.run_of(1, 1, ["a.py"]), self.run_of(1, 2, ["b.py"])]), set())


class BacktestTest(unittest.TestCase):
    REPO = "future-agi/future-agi"
    SINCE = datetime.datetime(2026, 12, 6, tzinfo=datetime.timezone.utc)
    UNTIL = datetime.datetime(2026, 12, 7, 23, tzinfo=datetime.timezone.utc)

    def run_of(self, number, day, pr, **fields):
        return {
            "id": number,
            "created_at": f"2026-12-0{day}T10:00:00Z",
            "run_started_at": f"2026-12-0{day}T10:00:00Z",
            "updated_at": f"2026-12-0{day}T10:40:00Z",
            "head_branch": f"fix/{number}",
            "head_sha": f"{number:040d}",
            "head_repository": {"full_name": self.REPO},
            "pull_requests": [{"number": pr, "base": {"ref": "dev", "sha": "b" * 40}}],
            **fields,
        }

    def fake(self):
        runs = {
            "2026-12-06": [
                # Changed the failing test: arm 0 runs it.
                self.run_of(1, 6, 11),
                # Changed only a source file; the failing test is slow: an escape.
                self.run_of(2, 6, 12),
                # A draft (no shards), a rollup and a fork: never replayed.
                self.run_of(3, 6, 13, updated_at="2026-12-06T10:04:00Z"),
                self.run_of(4, 6, 14, head_branch="chore/devflow-train-1"),
                self.run_of(5, 6, 15, head_repository={"full_name": "fork/future-agi"}),
            ],
            "2026-12-07": [
                # A failing cheap test: arm 0 runs it.
                self.run_of(6, 7, 16),
                # The failed shard passed on retry: no confirmed failure.
                self.run_of(7, 7, 17),
            ],
        }
        logs = {
            1: shard_log("FAILED app/tests/test_slow.py::t - x", "##[group]Retry of 1 failed test(s)",
                         "FAILED app/tests/test_slow.py::t - x", "##[endgroup]"),
            2: shard_log(*[f"FAILED other/tests/test_other.py::t{n} - x" for n in range(11)]),
            6: shard_log("FAILED app/tests/test_cheap.py::t - x", "##[group]Retry of 1 failed test(s)",
                         "FAILED app/tests/test_cheap.py::t - x", "##[endgroup]"),
            7: shard_log("FAILED app/tests/test_cheap.py::u - x", "##[group]Retry of 1 failed test(s)", "##[endgroup]"),
        }
        changed = {1: [SLOW], 2: [LOGIC], 6: [LOGIC]}
        calls = []

        def api(endpoint):
            calls.append(endpoint)
            if "/workflows/backend-ci.yml/runs?" in endpoint:
                day = endpoint.split("created=")[1].split("&")[0]
                return json.dumps({"workflow_runs": runs.get(day, [])}).encode()
            if "/jobs?" in endpoint:
                number = int(endpoint.split("/runs/")[1].split("/")[0])
                jobs = [{"id": number * 100 + 1, "name": "pytest shard 1", "conclusion": "failure"},
                        {"id": number * 100 + 2, "name": "metrics shard 3", "conclusion": "failure"},
                        {"id": number * 100 + 3, "name": "Backend Tests Pass", "conclusion": "failure"}]
                return json.dumps({"jobs": jobs}).encode()
            if endpoint.endswith("/logs"):
                job = int(endpoint.split("/jobs/")[1].split("/")[0])
                self.assertEqual(job % 100, 1, "only main shard logs are read")
                return logs[job // 100].encode()
            if "/compare/" in endpoint:
                number = int(endpoint.rsplit("...", 1)[1])
                return json.dumps({"files": [{"filename": p, "status": "modified"} for p in changed[number]]}).encode()
            raise AssertionError(endpoint)

        return api, calls

    def test_each_arm_counts_escapes_over_qualifying_runs(self):
        api, calls = self.fake()
        record = impact["backtest"](api, self.REPO, self.SINCE, self.UNTIL, MAIN, SECONDS)
        self.assertEqual(record["candidates"], 4)  # runs 1, 2, 6, 7
        self.assertEqual(record["dropped"], {"failed main shards without a confirmed test failure": 1})
        self.assertEqual(sorted(run["run"] for run in record["qualifying"]), [1, 2, 6])
        self.assertEqual(
            record["arms"],
            [{"arm": 0, "n": 3, "escapes": 1, "escape_rate": 0.3333, "full_runs": 0,
              "mean_test_min": 1.7, "median_test_min": 0.0}],
        )
        escaped = [run["run"] for run in record["qualifying"] if run["arms"][0]["escape"]]
        self.assertEqual(escaped, [2])
        # 2 listings, then jobs + 1 log + compare per replayed run, jobs + log for run 7.
        self.assertEqual(record["rest_calls"], len(calls))
        self.assertEqual(len(calls), 2 + 3 * 3 + 2)
        table = impact["backtest_table"](record)
        self.assertIn("| 0 | 3 | 1 | 33.3% | 0 | 1.7 | 0.0 |", table)

    def test_the_budget_cuts_the_replay_short_and_is_never_passed(self):
        api, calls = self.fake()
        record = impact["backtest"](api, self.REPO, self.SINCE, self.UNTIL, MAIN, SECONDS, budget=6)
        self.assertLessEqual(len(calls), 6)
        self.assertLess(record["replayed"], 3)

    def test_a_failed_call_is_retried_once_and_a_cached_one_is_free(self):
        answers = [subprocess.CalledProcessError(1, "gh"), b"ok", subprocess.CalledProcessError(1, "gh"),
                   subprocess.CalledProcessError(1, "gh")]

        def api(endpoint):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with tempfile.TemporaryDirectory() as cache:
            budget = impact["Budget"](api, 10, cache)
            self.assertEqual(budget("a"), b"ok")
            self.assertEqual(budget("a"), b"ok")
            self.assertEqual(budget.calls, 2)
            with self.assertRaises(subprocess.CalledProcessError):
                budget("b")
            self.assertEqual(budget.calls, 4)
        with self.assertRaises(impact["BudgetSpent"]):
            impact["Budget"](lambda endpoint: b"", 0)("c")

    def test_an_api_error_drops_one_run_and_the_replay_goes_on(self):
        api, calls = self.fake()

        def flaky(endpoint):
            if endpoint.endswith("/runs/1/jobs?filter=latest&per_page=100"):
                raise subprocess.CalledProcessError(1, "gh")
            return api(endpoint)

        record = impact["backtest"](flaky, self.REPO, self.SINCE, self.UNTIL, MAIN, SECONDS)
        self.assertEqual(record["dropped"]["API error"], 1)
        self.assertEqual(sorted(run["run"] for run in record["qualifying"]), [2, 6])

    def test_with_a_map_arm_one_catches_the_escape(self):
        api, _calls = self.fake()
        document = a_map(ran={LOGIC: [OTHER]})
        blobs = []
        record = impact["backtest"](
            api, self.REPO, self.SINCE, self.UNTIL, MAIN, SECONDS, Impact(document),
            read_blob=lambda revision, path: blobs.append((revision, path)) or b"X = 1\n",
        )
        rows = {row["arm"]: row["escapes"] for row in record["arms"]}
        self.assertEqual(rows, {0: 1, 1: 0, 2: 0})
        # Arm 2 reads the edited file at the merge base and at the head.
        self.assertIn(("b" * 40, LOGIC), blobs)


if __name__ == "__main__":
    unittest.main()
