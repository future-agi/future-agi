"""Tests for suite path ownership, collection pruning, and non-test module lists."""

import ast
import importlib.util
import json
import os
import pathlib
import re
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


suite_paths = _load("suite_paths_under_test", "suite_paths.py")
shard_plan = _load("shard_plan_for_suite_tests", "shard_plan.py")
check_collected_ids = _load(
    "check_collected_ids_for_suite_tests", "check_collected_ids.py"
)

try:
    import pytest as _pytest  # noqa: F401
except ImportError:
    HAS_PYTEST = False
else:
    HAS_PYTEST = True


class PredicateTest(unittest.TestCase):
    def test_metrics_predicates_match_expected_modules_and_exclude_legacy_filter(self):
        self.assertTrue(
            suite_paths.is_metrics_relpath("tracer/tests/test_metric_foo.py")
        )
        self.assertTrue(
            suite_paths.is_metrics_relpath("tracer/tests/test_derived_metric_bar.py")
        )
        self.assertFalse(
            suite_paths.is_metrics_relpath(
                "tracer/tests/test_metric_filters_comprehensive.py"
            )
        )
        self.assertFalse(
            suite_paths.is_metrics_relpath("tracer/tests/sub/test_metric_nested.py")
        )
        self.assertFalse(suite_paths.is_metrics_relpath("tracer/tests/conftest.py"))
        self.assertFalse(suite_paths.is_metrics_relpath("other/tests/test_metric_x.py"))

    def test_agentic_eval_predicates_match_directory_and_nested_files(self):
        self.assertTrue(suite_paths.is_agentic_eval_relpath("ee/tests/agentic_eval"))
        self.assertTrue(
            suite_paths.is_agentic_eval_relpath(
                "ee/tests/agentic_eval/test_evaluator.py"
            )
        )
        self.assertTrue(
            suite_paths.is_agentic_eval_relpath(
                "ee/tests/agentic_eval/nested/test_deep.py"
            )
        )
        self.assertFalse(
            suite_paths.is_agentic_eval_relpath("ee/tests/agentic_eval_other/test_a.py")
        )
        self.assertFalse(suite_paths.is_agentic_eval_relpath("ee/tests/test_other.py"))

    def test_suite_for_relpath_partitions_all_three_suites(self):
        self.assertEqual(
            suite_paths.suite_for_relpath("tracer/tests/test_metric_a.py"),
            "metrics",
        )
        self.assertEqual(
            suite_paths.suite_for_relpath("ee/tests/agentic_eval/test_a.py"),
            "agentic_eval",
        )
        self.assertEqual(
            suite_paths.suite_for_relpath(
                "tracer/tests/test_metric_filters_comprehensive.py"
            ),
            "main",
        )
        self.assertEqual(
            suite_paths.suite_for_relpath("simulate/tests/test_basic.py"),
            "main",
        )

    def test_normalize_relpath_handles_root_inside_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "futureagi"
            outside = pathlib.Path(tmp) / "other" / "test_x.py"
            inside = root / "tracer" / "tests" / "test_metric_a.py"
            inside.parent.mkdir(parents=True)
            outside.parent.mkdir(parents=True)
            inside.write_text("")
            outside.write_text("")
            self.assertEqual(suite_paths.normalize_relpath(root, root), "")
            self.assertEqual(
                suite_paths.normalize_relpath(inside, root),
                "tracer/tests/test_metric_a.py",
            )
            self.assertIsNone(suite_paths.normalize_relpath(outside, root))
            self.assertTrue(suite_paths.is_metrics_module(inside, root))
            self.assertFalse(suite_paths.is_metrics_module(outside, root))


class MarkExprTest(unittest.TestCase):
    def test_infers_exact_ci_conjunctions(self):
        cases = [
            ("not metrics and not agentic_eval", "main"),
            ("not agentic_eval and not metrics", "main"),
            ("not metrics and not agentic_eval and not slow", "main"),
            ("metrics", "metrics"),
            ("metrics and not slow", "metrics"),
            ("agentic_eval", "agentic_eval"),
            ("agentic_eval and not live_llm", "agentic_eval"),
        ]
        for expr, expected in cases:
            with self.subTest(expr=expr):
                self.assertEqual(suite_paths.infer_suite_from_markexpr(expr), expected)

    def test_returns_none_for_ambiguous_or_disjunctive_expressions(self):
        cases = [
            None,
            "",
            "   ",
            "metrics or agentic_eval",
            "not (metrics or agentic_eval)",
            "metrics and agentic_eval",
            "metrics and not metrics",
            "agentic_eval and not agentic_eval",
            "not metrics",
            "not agentic_eval",
            "slow",
        ]
        for expr in cases:
            with self.subTest(expr=expr):
                self.assertIsNone(suite_paths.infer_suite_from_markexpr(expr))


class IgnoreTest(unittest.TestCase):
    def test_never_ignores_conftest_or_non_test_helpers(self):
        for suite in suite_paths.SUITES:
            for rel in (
                "conftest.py",
                "tracer/conftest.py",
                "tracer/tests/conftest.py",
                "ee/tests/agentic_eval/conftest.py",
                "tracer/tests/_ch_seed.py",
            ):
                with self.subTest(suite=suite, rel=rel):
                    self.assertFalse(
                        suite_paths.should_ignore_for_suite(
                            rel, is_dir=False, suite=suite
                        )
                    )

    def test_non_test_production_modules_are_ignored_in_every_suite(self):
        for suite in suite_paths.SUITES:
            for rel in suite_paths.NON_TEST_MODULES:
                self.assertTrue(
                    suite_paths.should_ignore_for_suite(rel, is_dir=False, suite=suite),
                    f"{suite} should ignore non-test module {rel}",
                )

    def test_suite_directory_and_file_pruning(self):
        # metrics: only root -> tracer -> tracer/tests and metrics test files.
        self.assertFalse(
            suite_paths.should_ignore_for_suite("tracer", is_dir=True, suite="metrics")
        )
        self.assertFalse(
            suite_paths.should_ignore_for_suite(
                "tracer/tests", is_dir=True, suite="metrics"
            )
        )
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "simulate", is_dir=True, suite="metrics"
            )
        )
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "tracer/tests/sub", is_dir=True, suite="metrics"
            )
        )
        self.assertFalse(
            suite_paths.should_ignore_for_suite(
                "tracer/tests/test_metric_a.py", is_dir=False, suite="metrics"
            )
        )
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "tracer/tests/test_other.py", is_dir=False, suite="metrics"
            )
        )

        # agentic_eval: only root -> ee -> ee/tests -> ee/tests/agentic_eval/**.
        self.assertFalse(
            suite_paths.should_ignore_for_suite("ee", is_dir=True, suite="agentic_eval")
        )
        self.assertFalse(
            suite_paths.should_ignore_for_suite(
                "ee/tests/agentic_eval/nested", is_dir=True, suite="agentic_eval"
            )
        )
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "tracer", is_dir=True, suite="agentic_eval"
            )
        )
        self.assertFalse(
            suite_paths.should_ignore_for_suite(
                "ee/tests/agentic_eval/test_x.py", is_dir=False, suite="agentic_eval"
            )
        )
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "ee/tests/test_other.py", is_dir=False, suite="agentic_eval"
            )
        )

        # main: prunes ee/tests/agentic_eval dir and metrics files; keeps everything else.
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "ee/tests/agentic_eval", is_dir=True, suite="main"
            )
        )
        self.assertFalse(
            suite_paths.should_ignore_for_suite(
                "tracer/tests", is_dir=True, suite="main"
            )
        )
        self.assertTrue(
            suite_paths.should_ignore_for_suite(
                "tracer/tests/test_metric_a.py", is_dir=False, suite="main"
            )
        )
        self.assertFalse(
            suite_paths.should_ignore_for_suite(
                "tracer/tests/test_metric_filters_comprehensive.py",
                is_dir=False,
                suite="main",
            )
        )

    def test_unknown_suite_raises(self):
        with self.assertRaises(ValueError):
            suite_paths.should_ignore_for_suite("a.py", is_dir=False, suite="unknown")


class RepoIntegrityTest(unittest.TestCase):
    def test_non_test_modules_contain_zero_pytest_or_unittest_tests(self):
        checked = 0
        for rel in sorted(suite_paths.NON_TEST_MODULES):
            path = BACKEND / rel
            if not path.is_file():
                # Enterprise files may be absent in an OSS-stripped checkout.
                self.assertTrue(
                    rel.startswith("ee/"),
                    f"non-EE NON_TEST_MODULES entry missing from disk: {rel}",
                )
                continue
            checked += 1
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertFalse(
                        node.name.startswith("test_"),
                        f"{rel} defines test function {node.name!r}",
                    )
                elif isinstance(node, ast.ClassDef):
                    for base in node.bases:
                        base_name = ast.unparse(base)
                        self.assertNotIn(
                            "TestCase",
                            base_name,
                            f"{rel} defines TestCase subclass {node.name!r}",
                        )
        self.assertGreaterEqual(checked, 10)

    def test_suite_markers_are_assigned_only_in_the_two_conftest_files(self):
        marker_re = re.compile(r"\bmark\.(?:metrics|agentic_eval)\b")
        allowed = {
            "tracer/tests/conftest.py",
            "ee/tests/agentic_eval/conftest.py",
        }
        skip_dirs = {".venv", "__pycache__", ".pytest_cache", "node_modules", ".ci"}
        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(BACKEND):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                full = pathlib.Path(dirpath) / name
                rel = full.relative_to(BACKEND).as_posix()
                if rel in allowed:
                    continue
                text = full.read_text(encoding="utf-8", errors="replace")
                if marker_re.search(text):
                    hits.append(rel)
        self.assertEqual(
            hits,
            [],
            f"metrics/agentic_eval markers must only be assigned by conftest via suite_paths: {hits}",
        )

    def test_conftests_delegate_to_suite_paths(self):
        tracer_conftest = (BACKEND / "tracer/tests/conftest.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("suite_paths.py", tracer_conftest)
        self.assertIn("is_metrics_module", tracer_conftest)
        agentic_conftest = BACKEND / "ee/tests/agentic_eval/conftest.py"
        if agentic_conftest.is_file():
            text = agentic_conftest.read_text(encoding="utf-8")
            self.assertIn("suite_paths.py", text)
            self.assertIn("is_agentic_eval_module", text)


@unittest.skipUnless(HAS_PYTEST, "requires pytest in the active Python environment")
class PytestPluginIntegrationTest(unittest.TestCase):
    def _clean_env(self, **extra: str) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("DJANGO_SETTINGS_MODULE", "PYTEST_ADDOPTS")
        }
        env["PYTHONPATH"] = str(CI_DIR)
        env.update(extra)
        return env

    def _run_pytest(self, cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-o",
                "addopts=",
                "--noconftest",
                "-p",
                "no:django",
                "-p",
                "collected_ids",
                *args,
            ],
            cwd=cwd,
            env=self._clean_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _make_mini_tree(self, root: pathlib.Path) -> None:
        (root / "pytest.ini").write_text(
            "[pytest]\nmarkers =\n    metrics: m\n    agentic_eval: a\n",
            encoding="utf-8",
        )
        (root / "tracer/tests").mkdir(parents=True)
        (root / "simulate/tests").mkdir(parents=True)
        (root / "tracer/tests/test_metric_one.py").write_text(
            "import pytest\n@pytest.mark.metrics\ndef test_m1():\n    assert True\n",
            encoding="utf-8",
        )
        (root / "simulate/tests/test_boom_if_imported.py").write_text(
            "raise RuntimeError('main module must not be imported during metrics collection')\n",
            encoding="utf-8",
        )

    def test_metrics_suite_prunes_main_modules_without_importing_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self._make_mini_tree(root)
            out = root / "collected.txt"
            proc = self._run_pytest(
                root,
                "--collect-only",
                "-q",
                "--ci-suite=metrics",
                f"--ci-collected-ids={out}",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertTrue(
                lines[0].endswith(" tracer/tests/test_metric_one.py::test_m1")
            )

            # An unmarked item inside the metrics path fails closed.
            (root / "tracer/tests/test_metric_one.py").write_text(
                "def test_unmarked():\n    assert True\n",
                encoding="utf-8",
            )
            bad = self._run_pytest(root, "--collect-only", "-q", "--ci-suite=metrics")
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("missing metrics marker", bad.stdout + bad.stderr)

    def test_main_suite_fails_closed_if_stray_metrics_marker_is_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "pytest.ini").write_text(
                "[pytest]\nmarkers =\n    metrics: m\n", encoding="utf-8"
            )
            (root / "simulate/tests").mkdir(parents=True)
            (root / "simulate/tests/test_stray.py").write_text(
                "import pytest\n@pytest.mark.metrics\ndef test_wrong_place():\n    assert True\n",
                encoding="utf-8",
            )
            proc = self._run_pytest(root, "--collect-only", "-q", "--ci-suite=main")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("carries suite marker", proc.stdout + proc.stderr)

    def test_hybrid_shard_plan_runs_owned_and_shared_disjointly_and_passes_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            (root / "app/tests").mkdir(parents=True)
            (root / "app/tests/test_shared.py").write_text(
                "def test_s1(): assert True\n"
                "def test_s2(): assert True\n"
                "def test_s3(): assert True\n"
                "def test_s4(): assert True\n",
                encoding="utf-8",
            )
            (root / "app/tests/test_owned_a.py").write_text(
                "import os\n"
                "if os.environ.get('EXPECT_GROUP') == '2':\n"
                "    raise RuntimeError('shard 2 must never import shard 1 owned file')\n"
                "def test_a1(): assert True\n",
                encoding="utf-8",
            )
            (root / "app/tests/test_owned_b.py").write_text(
                "import os\n"
                "if os.environ.get('EXPECT_GROUP') == '1':\n"
                "    raise RuntimeError('shard 1 must never import shard 2 owned file')\n"
                "def test_b1(): assert True\n",
                encoding="utf-8",
            )
            durations = {
                "app/tests/test_shared.py::test_s1": 100.0,
                "app/tests/test_shared.py::test_s2": 100.0,
                "app/tests/test_shared.py::test_s3": 100.0,
                "app/tests/test_shared.py::test_s4": 100.0,
                "app/tests/test_owned_a.py::test_a1": 20.0,
                "app/tests/test_owned_b.py::test_b1": 15.0,
            }
            dur_path = root / ".test_durations"
            dur_path.write_text(json.dumps(durations), encoding="utf-8")
            plan = shard_plan.build_plan(
                root, dur_path, splits=2, suite="main", heavy_threshold=300.0
            )
            plan_path = root / ".ci-shard-plan.json"
            plan_path.write_bytes(shard_plan.canonical_bytes(plan))
            # Verify shard 1 owns test_owned_a and shard 2 owns test_owned_b.
            self.assertEqual(plan["shared"], ["app/tests/test_shared.py"])
            self.assertEqual(plan["shards"]["1"], ["app/tests/test_owned_a.py"])
            self.assertEqual(plan["shards"]["2"], ["app/tests/test_owned_b.py"])

            record_paths: list[str] = []
            executed_all: list[str] = []
            for group in (1, 2):
                art = root / f"collected-ids-main-{group}"
                art.mkdir()
                env = self._clean_env(EXPECT_GROUP=str(group))
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-o",
                        "addopts=",
                        "--noconftest",
                        "-p",
                        "no:django",
                        "-p",
                        "collected_ids",
                        "-v",
                        "--ci-suite=main",
                        f"--ci-shard-plan={plan_path}",
                        f"--ci-shard-group={group}",
                        f"--ci-collected-ids={art / 'collected-ids.txt'}",
                        f"--ci-collected-shared-ids={art / 'collected-ids-shared.txt'}",
                        f"--ci-shard-plan-digest={art / 'shard-plan.sha256'}",
                        f"--durations-path={dur_path}",
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                record_paths.append(str(art / "collected-ids.txt"))
                for line in proc.stdout.splitlines():
                    if " PASSED" in line:
                        executed_all.append(line.split(" PASSED", 1)[0].strip())

            # Every single test across shared + both owned files executed exactly once.
            self.assertEqual(len(executed_all), 6)
            self.assertEqual(set(executed_all), set(durations))
            # Parity checker accepts the two hybrid shard records.
            self.assertEqual(
                check_collected_ids.main(
                    ["check_collected_ids.py", str(len(record_paths)), *record_paths]
                ),
                0,
            )
            # Corrupting one shard's shared collection fails closed.
            bad_shared = root / "collected-ids-main-2/collected-ids-shared.txt"
            bad_shared.write_text(
                "app/tests/test_shared.py::test_s1\n", encoding="utf-8"
            )
            self.assertEqual(
                check_collected_ids.main(
                    ["check_collected_ids.py", str(len(record_paths)), *record_paths]
                ),
                1,
            )

    def test_conftest_hook_order_with_collect_ignore_glob_and_dynamic_markers(self):
        # Exercises real conftest loading (no --noconftest):
        # 1. Root conftest collect_ignore_glob ignores a file inside a kept dir
        #    BEFORE SuitePathFilter.pytest_ignore_collect (trylast) runs.
        # 2. tracer/tests/conftest.py attaches pytest.mark.metrics dynamically
        #    BEFORE SuitePathFilter.pytest_collection_modifyitems checks marks.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "pytest.ini").write_text(
                "[pytest]\nmarkers =\n    metrics: m\n    agentic_eval: a\n",
                encoding="utf-8",
            )
            (root / "conftest.py").write_text(
                'collect_ignore_glob = ["app/tests/test_ignored_ch25.py"]\n',
                encoding="utf-8",
            )
            (root / "tracer/tests").mkdir(parents=True)
            (root / "tracer/tests/_ch25_ignore.txt").write_text(
                "app/tests/test_ignored_ch25.py\n",
                encoding="utf-8",
            )
            (root / "tracer/tests/conftest.py").write_text(
                "import pytest\n"
                "def pytest_collection_modifyitems(items):\n"
                "    for item in items:\n"
                "        if item.path.name.startswith('test_metric_'):\n"
                "            item.add_marker(pytest.mark.metrics)\n",
                encoding="utf-8",
            )
            (root / "tracer/tests/test_metric_dynamic.py").write_text(
                "def test_dyn_metric():\n    assert True\n",
                encoding="utf-8",
            )
            (root / "app/tests").mkdir(parents=True)
            (root / "app/tests/test_kept.py").write_text(
                "def test_kept_ok():\n    assert True\n",
                encoding="utf-8",
            )
            (root / "app/tests/test_ignored_ch25.py").write_text(
                "raise RuntimeError('ignored by collect_ignore_glob, must not import')\n",
                encoding="utf-8",
            )
            dur_path = root / ".test_durations"
            dur_path.write_text("{}", encoding="utf-8")
            plan = shard_plan.build_plan(root, dur_path, splits=1, suite="main")
            plan_path = root / ".ci-shard-plan.json"
            plan_path.write_bytes(shard_plan.canonical_bytes(plan))
            self.assertEqual(plan["shards"]["1"], ["app/tests/test_kept.py"])

            env = self._clean_env()
            main_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "-p",
                    "no:django",
                    "-p",
                    "collected_ids",
                    "-q",
                    "--ci-suite=main",
                    f"--ci-shard-plan={plan_path}",
                    "--ci-shard-group=1",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                main_proc.returncode, 0, main_proc.stdout + main_proc.stderr
            )
            self.assertIn("1 passed", main_proc.stdout)

            metrics_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "-p",
                    "no:django",
                    "-p",
                    "collected_ids",
                    "-q",
                    "--ci-suite=metrics",
                    "-m",
                    "metrics",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                metrics_proc.returncode, 0, metrics_proc.stdout + metrics_proc.stderr
            )
            self.assertIn("1 passed", metrics_proc.stdout)

    def test_auto_inferred_suite_without_ci_suite_and_at_file_opt_out(self):
        """Pinned GCE shards omit --ci-suite; no-args auto-infers, @file opts out."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "pytest.ini").write_text(
                "[pytest]\nmarkers =\n    metrics\n    agentic_eval\n",
                encoding="utf-8",
            )
            (root / "tracer/tests").mkdir(parents=True)
            (root / "tracer/tests/conftest.py").write_text(
                "import pytest\n"
                "def pytest_collection_modifyitems(items):\n"
                "    for item in items:\n"
                "        if item.path.name.startswith('test_metric_'):\n"
                "            item.add_marker(pytest.mark.metrics)\n",
                encoding="utf-8",
            )
            (root / "tracer/tests/test_metric_only.py").write_text(
                "import os\n"
                "if os.environ.get('FAIL_ON_METRIC_IMPORT') == '1':\n"
                "    raise RuntimeError('metrics file imported during main suite')\n"
                "def test_metric_item():\n"
                "    assert True\n",
                encoding="utf-8",
            )
            (root / "ee/tests/agentic_eval").mkdir(parents=True)
            (root / "ee/tests/agentic_eval/test_ae_only.py").write_text(
                "raise RuntimeError('agentic_eval file must not be imported')\n",
                encoding="utf-8",
            )
            (root / "app/tests").mkdir(parents=True)
            (root / "app/tests/test_main_only.py").write_text(
                "import os\n"
                "if os.environ.get('FAIL_ON_MAIN_IMPORT') == '1':\n"
                "    raise RuntimeError('main file imported during metrics suite')\n"
                "def test_main_item():\n"
                "    assert True\n",
                encoding="utf-8",
            )

            # 1. No --ci-suite and no positional args with main -m -> auto-infers main.
            main_ids = root / "main-ids.txt"
            main_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "-p",
                    "no:django",
                    "-p",
                    "collected_ids",
                    "-q",
                    "-m",
                    "not metrics and not agentic_eval",
                    f"--ci-collected-ids={main_ids}",
                ],
                cwd=root,
                env=self._clean_env(FAIL_ON_METRIC_IMPORT="1"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                main_proc.returncode, 0, main_proc.stdout + main_proc.stderr
            )
            self.assertIn("1 passed", main_proc.stdout)
            self.assertEqual(
                [
                    line.split(" ", 1)[1]
                    for line in main_ids.read_text(encoding="utf-8").splitlines()
                ],
                ["app/tests/test_main_only.py::test_main_item"],
            )

            # 2. No --ci-suite and no positional args with metrics -m -> auto-infers metrics.
            metrics_ids = root / "metrics-ids.txt"
            metrics_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "-p",
                    "no:django",
                    "-p",
                    "collected_ids",
                    "-q",
                    "-m",
                    "metrics",
                    f"--ci-collected-ids={metrics_ids}",
                ],
                cwd=root,
                env=self._clean_env(FAIL_ON_MAIN_IMPORT="1"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                metrics_proc.returncode, 0, metrics_proc.stdout + metrics_proc.stderr
            )
            self.assertIn("1 passed", metrics_proc.stdout)
            self.assertEqual(
                [
                    line.split(" ", 1)[1]
                    for line in metrics_ids.read_text(encoding="utf-8").splitlines()
                ],
                ["tracer/tests/test_metric_only.py::test_metric_item"],
            )

            # 3. @failed-ids.txt opts out of auto-inference so explicit targets outside
            #    the inferred suite path are still collected and run.
            (root / "app/tests/test_optout.py").write_text(
                "import pytest\n"
                "@pytest.mark.metrics\n"
                "def test_explicit_target():\n"
                "    assert True\n",
                encoding="utf-8",
            )
            failed_file = root / "failed-ids.txt"
            failed_file.write_text(
                "app/tests/test_optout.py::test_explicit_target\n",
                encoding="utf-8",
            )
            rerun_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "-p",
                    "no:django",
                    "-p",
                    "collected_ids",
                    "-q",
                    "-m",
                    "metrics",
                    f"@{failed_file}",
                ],
                cwd=root,
                env=self._clean_env(),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                rerun_proc.returncode, 0, rerun_proc.stdout + rerun_proc.stderr
            )
            self.assertIn("1 passed", rerun_proc.stdout)

    def test_lazy_module_import_clears_and_restores_workspace_context(self):
        """collected_ids clears active workspace context during lazy module imports."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            (root / "tfc/middleware").mkdir(parents=True)
            (root / "tfc/__init__.py").write_text("", encoding="utf-8")
            (root / "tfc/middleware/__init__.py").write_text("", encoding="utf-8")
            (root / "tfc/middleware/workspace_context.py").write_text(
                "from contextlib import contextmanager\n"
                "from contextvars import ContextVar\n"
                "_ws = ContextVar('ws', default=None)\n"
                "_org = ContextVar('org', default=None)\n"
                "_user = ContextVar('user', default=None)\n"
                "def get_current_workspace(): return _ws.get()\n"
                "def get_current_organization(): return _org.get()\n"
                "def get_current_user(): return _user.get()\n"
                "def set_workspace_context(*, workspace=None, organization=None, user=None):\n"
                "    _ws.set(workspace); _org.set(organization); _user.set(user)\n"
                "@contextmanager\n"
                "def restored_workspace_context(*, workspace=None, organization=None, user=None):\n"
                "    t1, t2, t3 = _ws.set(workspace), _org.set(organization), _user.set(user)\n"
                "    try:\n"
                "        yield\n"
                "    finally:\n"
                "        _user.reset(t3); _org.reset(t2); _ws.reset(t1)\n",
                encoding="utf-8",
            )
            (root / "lazy_views.py").write_text(
                "from tfc.middleware.workspace_context import (\n"
                "    get_current_organization,\n"
                "    get_current_user,\n"
                "    get_current_workspace,\n"
                ")\n"
                "SEEN = (get_current_workspace(), get_current_organization(), get_current_user())\n",
                encoding="utf-8",
            )
            (root / "test_lazy.py").write_text(
                "import importlib\n"
                "from tfc.middleware.workspace_context import (\n"
                "    get_current_organization,\n"
                "    get_current_user,\n"
                "    get_current_workspace,\n"
                "    set_workspace_context,\n"
                ")\n"
                "def test_import_isolated():\n"
                "    set_workspace_context(workspace='ws-1', organization='org-1', user='u-1')\n"
                "    mod = importlib.import_module('lazy_views')\n"
                "    assert mod.SEEN == (None, None, None)\n"
                "    assert get_current_workspace() == 'ws-1'\n"
                "    assert get_current_organization() == 'org-1'\n"
                "    assert get_current_user() == 'u-1'\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    "--noconftest",
                    "-p",
                    "no:django",
                    "-p",
                    "collected_ids",
                    "-q",
                ],
                cwd=root,
                env=self._clean_env(PYTHONPATH=f"{CI_DIR}{os.pathsep}{root}"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("1 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
