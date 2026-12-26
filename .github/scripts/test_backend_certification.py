"""backend_certification.py on constructed JUnit files (python3 -I)."""

import json
import runpy
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
cert = runpy.run_path(str(SCRIPTS / "backend_certification.py"))
SHA = "0123456789abcdef0123456789abcdef01234567"

COMPOSE = """services:
  test-db:
    image: postgres:16-alpine@sha256:abc
    ports: ["15432:5432"]
  test-redis:
    image: redis:7-alpine
  test-clickhouse:
    image: clickhouse/clickhouse-server:25.3-alpine
  other:
    image: minio/minio
"""


def junit(cases):
    body = "".join(
        f'<testcase classname="{cls}" name="{name}" file="{file}">{extra}</testcase>'
        for cls, name, file, extra in cases
    )
    return f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{body}</testsuite></testsuites>'


class Certification(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        (self.root / "compose.yml").write_text(COMPOSE)

    def shard(self, dirname, filename, cases):
        path = self.root / "junit" / dirname / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(junit(cases))

    def run_main(self, verdict="success"):
        out = self.root / "out"
        rc = cert["main"](
            [
                "--sha", SHA,
                "--junit-dir", str(self.root / "junit"),
                "--verdict", verdict,
                "--compose-file", str(self.root / "compose.yml"),
                "--exclude", "pytest --ignore=tests/stress",
                "--run-url", "https://example.invalid/run/1",
                "--out-dir", str(out),
            ]
        )
        data = json.loads((out / "certification.json").read_text())
        return rc, data, (out / "certification.md").read_text()

    def green_shards(self):
        self.shard("junit-results-main-1", "junit-1.xml", [
            ("a.tests.test_x.TestX", "t1", "a/tests/test_x.py", ""),
            ("a.tests.test_x.TestX", "t2", "a/tests/test_x.py", '<skipped message="s"/>'),
        ])
        self.shard("junit-results-main-2", "junit-2.xml", [
            ("b.tests.test_y", "t3", "b/tests/test_y.py", ""),
        ])
        self.shard("junit-results-metrics-1", "junit-1.xml", [
            ("tracer.tests.test_m", "t4", "tracer/tests/test_m.py", ""),
        ])
        self.shard("agentic-eval-junit", "agentic-eval-junit.xml", [
            ("ae.test_z", "t5", "", ""),
        ])

    def test_green_run_certifies_with_per_file_counts(self):
        self.green_shards()
        rc, data, md = self.run_main()
        self.assertEqual(rc, 0)
        self.assertEqual(data["result"], "pass")
        self.assertEqual(data["tested_commit"], SHA)
        self.assertEqual(data["suites"], {"agentic_eval": ["1"], "main": ["1", "2"], "metrics": ["1"]})
        self.assertEqual(data["totals"], {"passed": 4, "failed": 0, "errors": 0, "skipped": 1, "tests": 5})
        self.assertEqual(data["files"]["a/tests/test_x.py"], {"passed": 1, "failed": 0, "errors": 0, "skipped": 1})
        self.assertIn("ae/test_z.py", data["files"])  # from classname when no file attribute
        self.assertEqual(
            data["services"],
            {
                "test-db": "postgres:16-alpine@sha256:abc",
                "test-redis": "redis:7-alpine",
                "test-clickhouse": "clickhouse/clickhouse-server:25.3-alpine",
            },
        )
        self.assertEqual(data["exclusions"], ["pytest --ignore=tests/stress"])
        self.assertIn(f"Backend certification for {SHA}", md)
        self.assertIn("**Result: PASS**", md)
        self.assertIn("| `a/tests/test_x.py` | 1 | 0 | 0 | 1 |", md)

    def test_a_failure_or_error_fails_even_with_a_green_verdict(self):
        self.green_shards()
        for tag in ("failure", "error"):
            with self.subTest(tag=tag):
                self.shard("junit-results-main-3", "junit-3.xml", [
                    ("c.test_c", "bad", "c/test_c.py", f'<{tag} message="x"/>'),
                ])
                rc, data, md = self.run_main()
                self.assertEqual(rc, 1)
                self.assertEqual(data["result"], "fail")
                self.assertIn("**Result: FAIL**", md)

    def retried_shard(self, node_ids, **changes):
        """A green shard whose first pass had failures, as Run shard uploads it:
        the first pass's JUnit file and the ids that passed on their one retry."""
        self.shard("junit-results-main-3", "junit-3.xml", [
            ("c.tests.test_c.TestC", "slow[a::b/c.py-1]", "", '<failure message="x"/>'),
            ("c.tests.test_c", "teardown", "", '<error message="x"/>'),
            ("c.tests.test_c", "steady", "", ""),
        ])
        listed = {"suite": "main", "group": 3, "sha": SHA, "passed_on_retry": node_ids, **changes}
        path = self.root / "junit" / "junit-results-main-3" / "flaky-tests-main-3.json"
        path.write_text(json.dumps(listed))
        return path

    RETRIED = ["c/tests/test_c.py::TestC::slow[a::b/c.py-1]", "c/tests/test_c.py::teardown"]

    def test_failures_that_passed_on_their_retry_certify_and_are_listed(self):
        self.green_shards()
        self.retried_shard(self.RETRIED)
        rc, data, md = self.run_main()
        self.assertEqual((rc, data["result"]), (0, "pass"))
        self.assertEqual(data["passed_on_retry"], self.RETRIED)
        self.assertEqual(data["totals"], {"passed": 7, "failed": 0, "errors": 0, "skipped": 1, "tests": 8})
        self.assertIn("## Passed on retry\n\n- `c/tests/test_c.py::TestC::slow[a::b/c.py-1]`\n", md)
        # A red required check still fails, whatever passed on retry.
        self.assertEqual(self.run_main("failure")[0], 1)

    def test_a_retry_list_covers_only_its_own_shard_commit_and_tests(self):
        self.green_shards()
        for name, node_ids, changes in (
            ("one failure not listed", self.RETRIED[:1], {}),
            ("another test of that name", ["d/tests/test_c.py::TestC::slow[a::b/c.py-1]", self.RETRIED[1]], {}),
            ("another commit", self.RETRIED, {"sha": "f" * 40}),
            ("another shard", self.RETRIED, {"group": 2}),
            ("another suite", self.RETRIED, {"suite": "metrics"}),
            ("ids that are not text", [1, 2], {}),
            ("no ids", None, {}),
        ):
            with self.subTest(name):
                self.retried_shard(node_ids, **changes)
                rc, data, _ = self.run_main()
                self.assertEqual((rc, data["result"]), (1, "fail"))
        for text in ("", "[]", "not json"):
            with self.subTest(text=text):
                self.retried_shard(self.RETRIED).write_text(text)
                self.assertEqual(self.run_main()[0], 1)
        # A list beside another shard's JUnit file says nothing about this one.
        with self.subTest("misplaced"):
            path = self.retried_shard(self.RETRIED)
            path.rename(self.root / "junit" / "junit-results-main-2" / path.name)
            self.assertEqual(self.run_main()[0], 1)

    def test_a_red_or_skipped_verdict_fails(self):
        self.green_shards()
        for verdict in ("failure", "skipped", "cancelled"):
            with self.subTest(verdict=verdict):
                rc, data, _ = self.run_main(verdict)
                self.assertEqual((rc, data["result"]), (1, "fail"))

    def test_no_junit_files_never_passes(self):
        (self.root / "junit").mkdir()
        rc, data, _ = self.run_main()
        self.assertEqual((rc, data["result"], data["totals"]["tests"]), (1, "fail", 0))

    def test_rejects_a_non_sha(self):
        (self.root / "junit").mkdir()
        with self.assertRaises(ValueError):
            cert["build"]("v1.2.3", str(self.root / "junit"), "success", {}, [])


if __name__ == "__main__":
    unittest.main()
