"""Unit tests for agentcc_mcp_migrate_secrets vault migration cutoff lookup."""

import unittest
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from django.core.management.base import CommandError

from agentcc.management.commands import agentcc_mcp_migrate_secrets as cmd


class AgentccMcpMigrateSecretsVaultCutoffTests(unittest.TestCase):
    def test_vault_migration_points_to_agentcc_mcp_credential(self):
        self.assertEqual(cmd.VAULT_MIGRATION, ("prism", "0042_agentcc_mcp_credential"))
        self.assertIn(("prism", "0042_agentcc_mcp_credential"), cmd.VAULT_MIGRATIONS)

    def test_cutoff_resolves_vault_migration_applied_timestamp(self):
        ts = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        mgr = MagicMock()
        mgr.filter.return_value.values_list.return_value.first.side_effect = [ts]
        with patch.object(cmd.MigrationRecorder.Migration, "objects", mgr):
            self.assertEqual(
                cmd._cutoff(None),
                (ts, "when migration prism.0042_agentcc_mcp_credential was applied"),
            )
        mgr.filter.assert_called_once_with(
            app="prism", name="0042_agentcc_mcp_credential"
        )

    def test_cutoff_falls_back_to_legacy_vault_migration_and_errors_when_absent(self):
        ts = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
        mgr = MagicMock()
        mgr.filter.return_value.values_list.return_value.first.side_effect = [
            None,
            ts,
        ]
        with patch.object(cmd.MigrationRecorder.Migration, "objects", mgr):
            self.assertEqual(
                cmd._cutoff(None),
                (ts, "when migration prism.0035_gateway_v2_control_plane was applied"),
            )

        mgr_empty = MagicMock()
        mgr_empty.filter.return_value.values_list.return_value.first.return_value = None
        with patch.object(cmd.MigrationRecorder.Migration, "objects", mgr_empty):
            with self.assertRaisesRegex(
                CommandError, "prism.0042_agentcc_mcp_credential is not applied"
            ):
                cmd._cutoff(None)

    def test_cutoff_accepts_explicit_iso_servers_before(self):
        cutoff, source = cmd._cutoff("2026-12-12T10:30:00+00:00")
        self.assertEqual(cutoff, datetime(2026, 12, 12, 10, 30, tzinfo=UTC))
        self.assertEqual(source, "from --servers-before")
