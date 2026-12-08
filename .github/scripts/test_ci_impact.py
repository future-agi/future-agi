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

    def test_global_inputs_migrations_and_the_clickhouse_schema_run_everything(self):
        for path, reason in (
            ("futureagi/tfc/settings/base.py", "global input"),
            ("futureagi/uv.lock", "global input"),
            ("futureagi/requirements-dev.txt", "global input"),
            ("futureagi/.ci/collected_ids.py", "global input"),
            (".github/scripts/ci_impact.py", "global input"),
            ("futureagi/conftest.py", "global input"),
            ("futureagi/app/migrations/0002_x.py", "migration"),
            ("futureagi/tracer/services/clickhouse/v2/schema/t.sql", "ClickHouse schema"),
            ("deploy/clickhouse/init.sql", "global input"),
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
            code = impact["main"](["--timings", "missing", "--receipts", "missing", "--out", "x.json"])
        self.assertEqual(code, 0)
        self.assertIn("::warning title=Impact log::no record", out.getvalue())


if __name__ == "__main__":
    unittest.main()
