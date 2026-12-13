"""Unit tests for e2e/scripts/pytest_sdk_xdist_calls.py."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import pytest_sdk_xdist_calls as plugin  # noqa: E402


class FakePluginManager:
    def __init__(self, plugins):
        self._plugins = plugins

    def get_plugins(self):
        return list(self._plugins)


class FakeConfig:
    def __init__(self, plugins, *, workerinput=None, numprocesses=None):
        self.pluginmanager = FakePluginManager(plugins)
        if workerinput is not None:
            self.workerinput = workerinput
        self._numprocesses = numprocesses

    def getoption(self, name, default=None):
        if name == "numprocesses":
            return self._numprocesses
        return default


class FakeSession:
    def __init__(self, config):
        self.config = config


class FakeItem:
    def __init__(self, path, name):
        self.path = pathlib.Path(path)
        self.name = name
        self.markers = []

    def add_marker(self, marker):
        self.markers.append(marker)


class FakeUsageError(Exception):
    pass


def fake_pytest_module():
    mod = types.ModuleType("pytest")
    mod.UsageError = FakeUsageError
    mod.mark = types.SimpleNamespace(
        xdist_group=lambda name=None: ("xdist_group", name)
    )
    return mod


class TestPytestSdkXdistCalls(unittest.TestCase):
    def test_xdist_group_for_item_isolates_skills_and_sql_tests(self):
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_context_sets_live.py",
                "test_context_set_create_publish_and_release_preview",
            ),
            plugin.SKILLS_LIBRARY_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_skills_catalog_lifecycle",
            ),
            plugin.SKILLS_LIBRARY_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_skill_single_token_variant",
            ),
            plugin.SKILLS_LIBRARY_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_skill_read_nullability.py",
                "test_read_file_null_fields",
            ),
            plugin.SKILLS_LIBRARY_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_context_catalog_lifecycle",
            ),
            plugin.SKILLS_LIBRARY_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_scoped_consumption_lifecycle[skill]",
            ),
            plugin.SKILLS_LIBRARY_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_sql_job_on_synthetic_spans",
            ),
            plugin.SQL_QUERIES_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_sql_job_async_on_synthetic_spans",
            ),
            plugin.SQL_QUERIES_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_sql_poll.py",
                "test_polls_until_done",
            ),
            plugin.SQL_QUERIES_GROUP,
        )
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_generator.py",
                "test_a_contract_fix_the_contract_no_longer_needs_fails_the_build[annotation_queues.get]",
            ),
            plugin.SDK_GENERATOR_GROUP,
        )
        # Parametrized generator tests referencing skills or SQL must stay in sdk_generator.
        self.assertEqual(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_generator.py",
                "test_a_contract_fix_the_contract_no_longer_needs_fails_the_build[skills.create-sql]",
            ),
            plugin.SDK_GENERATOR_GROUP,
        )
        self.assertIsNone(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_all_operations_live.py",
                "test_datasets_full_lifecycle",
            )
        )
        self.assertIsNone(
            plugin.xdist_group_for_item(
                "python/tests/platform/test_datasets_live.py",
                "test_delete_removes_it",
            )
        )

    def test_record_and_verify_round_trip_across_workers(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls_dir = pathlib.Path(tmp) / "calls"
            conftest_a = types.SimpleNamespace(
                __file__="/repo/python/tests/platform/conftest.py",
                CALLED={"datasets.create": ["ok"], "skills.publish": ["ok"]},
            )
            conftest_b = types.SimpleNamespace(
                __file__="/repo/python/tests/platform/conftest.py",
                CALLED={"datasets.create": ["ok"], "projects.list": ["ok", "404"]},
            )
            controller_conftest = types.SimpleNamespace(
                __file__="/repo/python/tests/platform/conftest.py",
                CALLED={},
            )

            with mock.patch.dict(
                os.environ,
                {"FI_SDK_CALLS_MODE": "record", "FI_SDK_CALLS_DIR": str(calls_dir)},
                clear=False,
            ):
                # Controller process under xdist must not overwrite worker records.
                plugin.pytest_sessionfinish(
                    FakeSession(FakeConfig([controller_conftest], numprocesses=4)), 0
                )
                self.assertFalse(calls_dir.exists())

                plugin.pytest_sessionfinish(
                    FakeSession(
                        FakeConfig([conftest_a], workerinput={"workerid": "gw0"})
                    ),
                    0,
                )
                plugin.pytest_sessionfinish(
                    FakeSession(
                        FakeConfig([conftest_b], workerinput={"workerid": "gw1"})
                    ),
                    0,
                )

            self.assertEqual(
                sorted(p.name for p in calls_dir.glob("*.json")),
                ["gw0.json", "gw1.json"],
            )

            verify_conftest = types.SimpleNamespace(
                __file__="/repo/python/tests/platform/conftest.py",
                CALLED={},
            )
            fake_pytest = fake_pytest_module()
            with (
                mock.patch.dict(sys.modules, {"pytest": fake_pytest}),
                mock.patch.dict(
                    os.environ,
                    {"FI_SDK_CALLS_MODE": "verify", "FI_SDK_CALLS_DIR": str(calls_dir)},
                    clear=False,
                ),
            ):
                plugin.pytest_collection_modifyitems(
                    FakeSession(FakeConfig([verify_conftest])),
                    FakeConfig([verify_conftest]),
                    [],
                )

            self.assertEqual(
                verify_conftest.CALLED,
                {
                    "datasets.create": ["ok", "ok"],
                    "projects.list": ["ok", "404"],
                    "skills.publish": ["ok"],
                },
            )
            self.assertIsInstance(verify_conftest.CALLED, dict)
            # Verify mode freezes conftest.CALLED so verify-phase fixtures or tests
            # cannot mask missing record-phase coverage by recording new calls.
            with self.assertRaises(RuntimeError):
                verify_conftest.CALLED.setdefault("fabricated.op", []).append("ok")
            with self.assertRaises(RuntimeError):
                verify_conftest.CALLED["fabricated.op"] = ["ok"]
            with self.assertRaises(RuntimeError):
                verify_conftest.CALLED["datasets.create"].append("ok")

    def test_record_mode_marks_skills_and_sql_items_separately(self):
        items = [
            FakeItem("python/tests/platform/test_context_sets_live.py", "test_ctx"),
            FakeItem(
                "python/tests/platform/test_all_operations_live.py",
                "test_skills_catalog_lifecycle",
            ),
            FakeItem(
                "python/tests/platform/test_all_operations_live.py",
                "test_sql_job_on_synthetic_spans",
            ),
            FakeItem(
                "python/tests/platform/test_all_operations_live.py",
                "test_sql_job_async_on_synthetic_spans",
            ),
            FakeItem(
                "python/tests/platform/test_generator.py",
                "test_a_contract_fix_the_contract_no_longer_needs_fails_the_build[annotation_queues.get]",
            ),
            FakeItem(
                "python/tests/platform/test_all_operations_live.py",
                "test_dashboards_lifecycle",
            ),
        ]
        fake_pytest = fake_pytest_module()
        with (
            mock.patch.dict(sys.modules, {"pytest": fake_pytest}),
            mock.patch.dict(os.environ, {"FI_SDK_CALLS_MODE": "record"}, clear=False),
        ):
            plugin.pytest_collection_modifyitems(None, FakeConfig([]), items)
        self.assertEqual(items[0].markers, [("xdist_group", "skills_library")])
        self.assertEqual(items[1].markers, [("xdist_group", "skills_library")])
        self.assertEqual(items[2].markers, [("xdist_group", "sql_queries")])
        self.assertEqual(items[3].markers, [("xdist_group", "sql_queries")])
        self.assertEqual(items[4].markers, [("xdist_group", "sdk_generator")])
        self.assertEqual(items[5].markers, [])

    def test_verify_fails_closed_when_records_missing_or_empty(self):
        verify_conftest = types.SimpleNamespace(
            __file__="/repo/python/tests/platform/conftest.py",
            CALLED={},
        )
        fake_pytest = fake_pytest_module()
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = pathlib.Path(tmp) / "empty"
            empty_dir.mkdir()
            zero_ops_dir = pathlib.Path(tmp) / "zero"
            zero_ops_dir.mkdir()
            (zero_ops_dir / "gw0.json").write_text(json.dumps({}), encoding="utf-8")

            for bad_dir in (pathlib.Path(tmp) / "missing", empty_dir, zero_ops_dir):
                with (
                    self.subTest(bad_dir=bad_dir.name),
                    mock.patch.dict(sys.modules, {"pytest": fake_pytest}),
                    mock.patch.dict(
                        os.environ,
                        {"FI_SDK_CALLS_MODE": "verify", "FI_SDK_CALLS_DIR": str(bad_dir)},
                        clear=False,
                    ),
                ):
                    with self.assertRaises(FakeUsageError):
                        plugin.pytest_collection_modifyitems(
                            None, FakeConfig([verify_conftest]), []
                        )

            # Missing conftest.CALLED also fails closed.
            valid_dir = pathlib.Path(tmp) / "valid"
            valid_dir.mkdir()
            (valid_dir / "gw0.json").write_text(
                json.dumps({"datasets.list": ["ok"]}), encoding="utf-8"
            )
            with (
                mock.patch.dict(sys.modules, {"pytest": fake_pytest}),
                mock.patch.dict(
                    os.environ,
                    {"FI_SDK_CALLS_MODE": "verify", "FI_SDK_CALLS_DIR": str(valid_dir)},
                    clear=False,
                ),
            ):
                with self.assertRaises(FakeUsageError):
                    plugin.pytest_collection_modifyitems(None, FakeConfig([]), [])


if __name__ == "__main__":
    unittest.main()
