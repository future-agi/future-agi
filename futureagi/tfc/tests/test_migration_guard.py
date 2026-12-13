"""Regression tests for OME-2633 part 2: non-ancestor DB migration guard."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from django.core.management.base import CommandError

from tfc import migration_guard


def test_find_unknown_applied_migrations_returns_empty_without_table():
    recorder = MagicMock()
    recorder.has_table.return_value = False
    with patch.object(migration_guard, "MigrationRecorder", return_value=recorder):
        assert migration_guard.find_unknown_applied_migrations(MagicMock()) == []


def test_find_unknown_applied_migrations_detects_non_ancestor_rows():
    recorder = MagicMock()
    recorder.has_table.return_value = True
    recorder.applied_migrations.return_value = {
        ("tracer", "0001_initial"): MagicMock(),
        ("tracer", "0144_hash_only_share_links"): MagicMock(),
        ("simulate", "0104_remove_agent_definition_api_key"): MagicMock(),
        ("external_uninstalled_app", "0001_initial"): MagicMock(),
    }
    loader = MagicMock()
    loader.disk_migrations = {
        ("tracer", "0001_initial"): object(),
        ("simulate", "0001_initial"): object(),
    }
    with (
        patch.object(migration_guard, "MigrationRecorder", return_value=recorder),
        patch.object(migration_guard, "MigrationLoader", return_value=loader),
    ):
        unknown = migration_guard.find_unknown_applied_migrations(MagicMock())

    assert unknown == [
        ("simulate", "0104_remove_agent_definition_api_key"),
        ("tracer", "0144_hash_only_share_links"),
    ]


def test_assert_ancestor_migration_history_refuses_unknown_rows():
    with (
        patch.object(
            migration_guard,
            "find_unknown_applied_migrations",
            return_value=[("tracer", "0144_hash_only_share_links")],
        ),
        pytest.raises(CommandError, match="Unknown applied Django migrations") as exc,
    ):
        migration_guard.assert_ancestor_migration_history(MagicMock(), env={})

    assert "tracer.0144_hash_only_share_links" in str(exc.value)
    assert "FI_ALLOW_UNKNOWN_MIGRATIONS=1" in str(exc.value)


def test_assert_ancestor_migration_history_allows_explicit_override():
    with (
        patch.object(
            migration_guard,
            "find_unknown_applied_migrations",
            return_value=[("tracer", "0144_hash_only_share_links")],
        ),
        patch.object(migration_guard.logger, "warning") as warn,
    ):
        migration_guard.assert_ancestor_migration_history(
            MagicMock(), env={"FI_ALLOW_UNKNOWN_MIGRATIONS": "1"}
        )

    warn.assert_called_once()
