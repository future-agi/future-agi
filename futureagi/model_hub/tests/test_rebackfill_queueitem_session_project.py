"""Unit tests for rebackfill_queueitem_session_project and CustomAIModelPrice schema."""

import ast
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError

from model_hub.management.commands.rebackfill_queueitem_session_project import (
    backfill_session_queueitems,
)


def _fake_qs(batches):
    """Build a chainable queryset mock yielding successive batches."""
    remaining = list(batches)

    class _QS:
        def filter(self, *args, **kwargs):
            return self

        def exclude(self, *args, **kwargs):
            return self

        def select_related(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def __getitem__(self, item):
            return remaining.pop(0) if remaining else []

    return _QS()


class RebackfillQueueItemSessionProjectTests(unittest.TestCase):
    def test_backfill_stamps_matching_org_and_rejects_mismatch_and_unresolvable(self):
        item_ok = SimpleNamespace(
            id=1,
            trace_session_id="sess-ok",
            project_id=None,
            queue=SimpleNamespace(organization_id="org-1"),
        )
        item_wrong_org = SimpleNamespace(
            id=2,
            trace_session_id="sess-other",
            project_id=None,
            queue=SimpleNamespace(organization_id="org-1"),
        )
        item_missing = SimpleNamespace(
            id=3,
            trace_session_id="sess-missing",
            project_id=None,
            queue=SimpleNamespace(organization_id="org-1"),
        )

        queue_mgr = MagicMock()
        bulk_mgr = MagicMock()
        queue_mgr.using.side_effect = [
            _fake_qs([[item_ok, item_wrong_org, item_missing], []]),
            bulk_mgr,
            _fake_qs([]),
        ]

        proj_qs = MagicMock()
        proj_qs.filter.return_value.values_list.return_value = [
            ("proj-1", "org-1"),
            ("proj-2", "org-2"),
        ]
        proj_mgr = MagicMock()
        proj_mgr.using.return_value = proj_qs

        def fake_resolve(session_ids, include_overlay=True):
            self.assertTrue(include_overlay)
            return {
                "sess-ok": {"project_id": "proj-1"},
                "sess-other": {"project_id": "proj-2"},
            }

        with (
            patch(
                "model_hub.management.commands.rebackfill_queueitem_session_project.QueueItem",
                SimpleNamespace(_base_manager=queue_mgr),
            ),
            patch(
                "model_hub.management.commands.rebackfill_queueitem_session_project.Project",
                SimpleNamespace(_base_manager=proj_mgr),
            ),
        ):
            stats = backfill_session_queueitems(
                using="default_direct", resolve_fn=fake_resolve
            )

        self.assertEqual(
            stats,
            {
                "stamped": 1,
                "unresolvable": 1,
                "org_mismatch": 1,
                "failed_batches": 0,
            },
        )
        self.assertEqual(item_ok.project_id, "proj-1")
        self.assertIsNone(item_wrong_org.project_id)
        self.assertIsNone(item_missing.project_id)
        bulk_mgr.bulk_update.assert_called_once_with(
            [item_ok], ["project_id"], batch_size=500
        )
        proj_mgr.using.assert_called_once_with("default_direct")

    def test_command_raises_command_error_on_clickhouse_failure(self):
        out = io.StringIO()
        with patch(
            "model_hub.management.commands.rebackfill_queueitem_session_project.backfill_session_queueitems",
            return_value={
                "stamped": 0,
                "unresolvable": 0,
                "org_mismatch": 0,
                "failed_batches": 2,
            },
        ):
            with self.assertRaisesRegex(CommandError, "2 batches"):
                call_command("rebackfill_queueitem_session_project", stdout=out)
        self.assertIn("failed_batches=2", out.getvalue())

    def test_0135_creates_custom_ai_model_price_without_unaliased_seed(self):
        mig_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "0135_datasets_experiments_v2_schema.py"
        )
        tree = ast.parse(mig_path.read_text(encoding="utf-8"))
        created_models = set()
        run_python_calls = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "CreateModel":
                    for kw in node.keywords:
                        if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                            created_models.add(kw.value.value)
                elif node.func.attr == "RunPython":
                    run_python_calls += 1
        self.assertIn("CustomAIModelPrice", created_models)
        self.assertEqual(run_python_calls, 1)
        mig_src = mig_path.read_text(encoding="utf-8")
        self.assertIn("alias = schema_editor.connection.alias", mig_src)
        self.assertIn("CustomAIModelPrice.objects.using(alias).bulk_create", mig_src)
