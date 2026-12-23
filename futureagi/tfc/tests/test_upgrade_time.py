"""Rows an earlier version wrote are older than the upgrade's migration."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tfc.utils import upgrade_time

APPLIED = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
def reads(monkeypatch):
    """A migration table with one row. Yields the number of times it was read."""
    calls = []

    class Recorder:
        def __init__(self, connection):
            pass

        def applied_migrations(self):
            calls.append(1)
            return {("app", "0001"): SimpleNamespace(applied=APPLIED)}

    monkeypatch.setattr(upgrade_time, "MigrationRecorder", Recorder)
    monkeypatch.setattr(upgrade_time, "_applied", {})
    return calls


@pytest.mark.parametrize(
    "created_at,expected",
    [
        (APPLIED - timedelta(seconds=1), True),
        (APPLIED, False),
        (APPLIED + timedelta(seconds=1), False),
        (None, False),
    ],
)
def test_compares_with_the_time_the_migration_was_applied(reads, created_at, expected):
    assert upgrade_time.created_before_migration(created_at, "app", "0001") is expected


def test_a_found_time_is_read_once(reads):
    for _ in range(3):
        upgrade_time.created_before_migration(APPLIED, "app", "0001")

    assert len(reads) == 1


def test_a_missing_migration_is_looked_up_again(reads):
    old = APPLIED - timedelta(days=1)

    assert not upgrade_time.created_before_migration(old, "app", "0002")
    assert not upgrade_time.created_before_migration(old, "app", "0002")

    assert len(reads) == 2


def test_the_migrations_in_use_exist():
    from pathlib import Path

    from model_hub.services.experiment_config_resolver import SAVED_FORMAT_MIGRATION
    from simulate.utils.prompt_optimizer_scope import LINEAGE_MIGRATION

    root = Path(__file__).resolve().parents[2]
    for app, name in (SAVED_FORMAT_MIGRATION, LINEAGE_MIGRATION):
        assert (root / app / "migrations" / f"{name}.py").is_file()
