"""Tests for Backend CI's hybrid file-level shard plan generator and verifier."""

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND = ROOT / "futureagi"
CI_DIR = BACKEND / ".ci"


def _load(name: str, filename: str):
    path = CI_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


shard_plan = _load("shard_plan_under_test", "shard_plan.py")
suite_paths = _load("suite_paths_for_shard_plan_tests", "suite_paths.py")


class PlanBuildAndValidateTest(unittest.TestCase):
    def _fixture_repo(self, root: pathlib.Path) -> pathlib.Path:
        (root / "pytest.ini").write_text(
            "[pytest]\n"
            "norecursedirs = .venv ignored_dir\n"
            "addopts = --ignore=legacy_ignored\n",
            encoding="utf-8",
        )
        files = [
            "app/tests/test_heavy.py",
            "app/tests/test_a.py",
            "app/tests/test_b.py",
            "app/tests/test_c.py",
            "app/tests/test_unmeasured.py",
            "tracer/tests/test_metric_one.py",
            "tracer/tests/test_metric_filters_comprehensive.py",
            "ee/tests/agentic_eval/test_eval.py",
            "ee/cloud/tests/test_private.py",
            "tests/stress/test_load.py",
            "ignored_dir/test_skip.py",
            "legacy_ignored/test_old.py",
            "simulate/models/test_execution.py",
        ]
        for rel in files:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("def test_ok(): pass\n", encoding="utf-8")
        (root / "tracer/tests/_ch25_ignore.txt").write_text(
            "# comment\napp/tests/test_c.py\n", encoding="utf-8"
        )
        durations = {
            "app/tests/test_heavy.py::test_1": 220.0,
            "app/tests/test_heavy.py::test_2": 180.0,
            "app/tests/test_a.py::test_1": 50.0,
            "app/tests/test_b.py::test_1": 30.0,
            "tracer/tests/test_metric_filters_comprehensive.py::test_1": 10.0,
        }
        dur_path = root / ".test_durations"
        dur_path.write_text(json.dumps(durations), encoding="utf-8")
        return dur_path

    def test_discovery_mirrors_pytest_ini_ch25_ee_cloud_and_suite_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._fixture_repo(root)
            self.assertEqual(
                shard_plan.discover_suite_files(root, suite="main"),
                [
                    "app/tests/test_a.py",
                    "app/tests/test_b.py",
                    "app/tests/test_heavy.py",
                    "app/tests/test_unmeasured.py",
                    "tracer/tests/test_metric_filters_comprehensive.py",
                ],
            )
            self.assertEqual(
                shard_plan.discover_suite_files(root, suite="metrics"),
                ["tracer/tests/test_metric_one.py"],
            )
            self.assertEqual(
                shard_plan.discover_suite_files(root, suite="agentic_eval"),
                ["ee/tests/agentic_eval/test_eval.py"],
            )

    def test_build_plan_is_deterministic_hybrid_and_verifies_against_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dur_path = self._fixture_repo(root)
            plan_a = shard_plan.build_plan(
                root, dur_path, splits=2, suite="main", heavy_threshold=300.0
            )
            plan_b = shard_plan.build_plan(
                root, dur_path, splits=2, suite="main", heavy_threshold=300.0
            )
            self.assertEqual(
                shard_plan.canonical_bytes(plan_a), shard_plan.canonical_bytes(plan_b)
            )
            self.assertEqual(
                shard_plan.plan_digest(plan_a), shard_plan.plan_digest(plan_b)
            )
            self.assertEqual(plan_a["shared"], ["app/tests/test_heavy.py"])
            shard1 = set(plan_a["shards"]["1"])
            shard2 = set(plan_a["shards"]["2"])
            self.assertEqual(shard1 & shard2, set())
            self.assertEqual(
                shard1 | shard2 | set(plan_a["shared"]),
                set(shard_plan.discover_suite_files(root, suite="main")),
            )
            shard_plan.verify_plan_covers_disk(plan_a, root)

            # Adding an unplanned file on disk fails closed.
            extra = root / "app/tests/test_new_unplanned.py"
            extra.write_text("def test_x(): pass\n", encoding="utf-8")
            with self.assertRaisesRegex(shard_plan.PlanError, "omits 1 test file"):
                shard_plan.verify_plan_covers_disk(plan_a, root)
            extra.unlink()

            # Deleting a planned file fails closed.
            (root / "app/tests/test_b.py").unlink()
            with self.assertRaisesRegex(shard_plan.PlanError, "absent test file"):
                shard_plan.verify_plan_covers_disk(plan_a, root)

    def test_single_split_puts_all_files_in_shard_one_with_no_shared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dur_path = self._fixture_repo(root)
            plan = shard_plan.build_plan(root, dur_path, splits=1, suite="main")
            self.assertEqual(plan["shared"], [])
            self.assertEqual(
                plan["shards"]["1"], shard_plan.discover_suite_files(root, suite="main")
            )

    def test_validate_plan_rejects_malformed_and_overlapping_plans(self):
        base = {
            "version": shard_plan.SCHEMA_VERSION,
            "suite": "main",
            "splits": 2,
            "shared": ["a/test_s.py"],
            "shards": {"1": ["a/test_1.py"], "2": ["a/test_2.py"]},
        }
        shard_plan.validate_plan(base, expected_suite="main", expected_splits=2)

        bad_cases = [
            ("wrong version", {**base, "version": 99}),
            ("wrong suite", {**base, "suite": "other"}),
            (
                "overlap shard/shard",
                {**base, "shards": {"1": ["a/test_1.py"], "2": ["a/test_1.py"]}},
            ),
            (
                "overlap shared/shard",
                {**base, "shards": {"1": ["a/test_s.py"], "2": ["a/test_2.py"]}},
            ),
            ("duplicate in shared", {**base, "shared": ["a/test_s.py", "a/test_s.py"]}),
            ("missing shard key", {**base, "shards": {"1": ["a/test_1.py"]}}),
            (
                "traversal path",
                {**base, "shards": {"1": ["../test_1.py"], "2": ["a/test_2.py"]}},
            ),
            ("empty coverage", {**base, "shared": [], "shards": {"1": [], "2": []}}),
        ]
        for label, payload in bad_cases:
            with self.subTest(case=label):
                with self.assertRaises(shard_plan.PlanError):
                    shard_plan.validate_plan(payload)


class LeastDurationSplitTest(unittest.TestCase):
    def test_partitions_items_disjointly_and_preserves_order(self):
        items = [f"f.py::test_{i}" for i in range(10)]
        durations = {
            "f.py::test_0": 50.0,
            "f.py::test_1": 45.0,
            "f.py::test_2": 40.0,
            "f.py::test_3": 35.0,
            "f.py::test_4": 30.0,
            # tests 5..9 unmeasured -> use average (40.0)
        }
        seen: list[str] = []
        for group in range(1, 4):
            selected, deselected = shard_plan.least_duration_split(
                items, splits=3, group=group, durations=durations, key_fn=lambda x: x
            )
            self.assertEqual(len(selected) + len(deselected), len(items))
            self.assertEqual(set(selected) & set(deselected), set())
            # Preserves original relative order.
            indices = [items.index(x) for x in selected]
            self.assertEqual(indices, sorted(indices))
            seen.extend(selected)
        self.assertEqual(len(seen), len(items))
        self.assertEqual(set(seen), set(items))


class RepoAndWorkflowWiringTest(unittest.TestCase):
    def test_cli_build_and_verify_succeed_on_live_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "plan.json"
            build = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(CI_DIR / "shard_plan.py"),
                    "build",
                    str(BACKEND),
                    str(BACKEND / ".test_durations"),
                    "19",
                    str(out),
                    "--suite",
                    "main",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            verify = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(CI_DIR / "shard_plan.py"),
                    "verify",
                    str(BACKEND),
                    str(out),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)
            plan = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(plan["splits"], 19)
            self.assertEqual(plan["suite"], "main")
            # Live repo main suite has 2,000+ test modules partitioned across 19 shards.
            total = len(plan["shared"]) + sum(len(v) for v in plan["shards"].values())
            self.assertGreater(total, 2000)

    def test_workflow_builds_plan_uploads_for_hosted_and_keeps_gce_bundle_clean(self):
        workflow = (ROOT / ".github/workflows/backend-ci.yml").read_text(
            encoding="utf-8"
        )
        plan_job = workflow.split("\n  plan:\n", 1)[1].split("\n  test:\n", 1)[0]
        self.assertIn("python3 -I futureagi/.ci/shard_plan.py build", plan_job)
        self.assertIn("futureagi/.ci-shard-plan.json", plan_job)
        # GCE's pinned runner expects Mode A full-suite records; plan file stays out of GCE bundle.
        gce_bundle = plan_job.split(
            "name: Write the shard plan and shard inputs for the GCE shard run", 1
        )[1].split("\n      - ", 1)[0]
        self.assertNotIn(".ci-shard-plan.json", gce_bundle)

        shard_job = workflow.split("\n  test:\n", 1)[1].split(
            "\n  saml-multiworker:\n", 1
        )[0]
        self.assertIn('--ci-shard-plan="$SHARD_PLAN"', shard_job)
        self.assertIn("--ci-shard-group=", shard_job)
        self.assertIn("--ci-collected-shared-ids=", shard_job)
        self.assertIn("--ci-shard-plan-digest=", shard_job)
        self.assertIn('--ci-suite="$SUITE"', shard_job)
        self.assertIn(".ci-shard-plan.json", shard_job)
        # gce-rerun keeps Mode A when rerunning a GCE shard so parity matches GCE peers.
        self.assertIn("needs.gce.outputs.leg != 'gce'", shard_job)


if __name__ == "__main__":
    unittest.main()
