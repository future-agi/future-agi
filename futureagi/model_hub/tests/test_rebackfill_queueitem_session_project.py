"""Unit tests for the rebackfill_queueitem_session_project command."""

import io
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
)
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

    def test_command_is_an_allowlisted_operator_mutation(self):
        # ModelHubConfig.ready() refuses to start a command missing from the
        # operator allowlist, so the repair could never run without this.
        self.assertIn(
            "rebackfill_queueitem_session_project", OPERATOR_STARTUP_MUTATION_COMMANDS
        )
        self.assertNotIn(
            "rebackfill_queueitem_session_project", STARTUP_SAFE_MANAGEMENT_COMMANDS
        )
