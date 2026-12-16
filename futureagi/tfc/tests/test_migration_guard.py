"""Bootstrap refuses a database that a non-ancestor build migrated."""

from __future__ import annotations

import pytest
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder

from tfc.management.commands import bootstrap_install as command
from tfc.migration_guard import (
    KNOWN_RENAMED_MIGRATIONS,
    OVERRIDE_ENV,
    check_migration_history,
    unknown_applied_migrations,
)

pytestmark = pytest.mark.django_db

GHOST = ("accounts", "9999_from_another_release_line")


def _record(app: str, name: str) -> None:
    MigrationRecorder(connection).record_applied(app, name)


def test_a_database_migrated_by_this_build_passes() -> None:
    assert unknown_applied_migrations(connection) == []
    assert check_migration_history(connection, env={}) == (None, [])


def test_unknown_applied_migration_is_refused_with_what_to_do() -> None:
    _record(*GHOST)

    refusal, unknown = check_migration_history(connection, env={})

    assert unknown == [GHOST]
    assert refusal.startswith("Unknown applied Django migrations")
    assert "accounts.9999_from_another_release_line" in refusal
    assert "Restore the database backup" in refusal
    assert OVERRIDE_ENV in refusal


def test_bootstrap_stops_before_migrate(monkeypatch: pytest.MonkeyPatch) -> None:
    _record(*GHOST)
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    ran: list[str] = []
    monkeypatch.setattr(command, "call", lambda name, log, **_: ran.append(name))

    with pytest.raises(command.BootstrapError, match="Unknown applied Django"):
        command.migrate_and_seed(lambda _: None)

    assert "migrate" not in ran


def test_override_continues_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _record(*GHOST)
    monkeypatch.setenv(OVERRIDE_ENV, "1")
    logged: list[str] = []

    command.migration_history(logged.append)

    assert logged == [
        f"1 applied migration(s) unknown to this build, continuing because "
        f"{OVERRIDE_ENV} is set"
    ]


def test_rows_of_an_app_this_build_does_not_ship_are_ignored() -> None:
    _record("some_optional_edition_app", "0001_initial")
    assert unknown_applied_migrations(connection) == []


def test_a_migration_renamed_on_the_main_line_is_not_unknown() -> None:
    for app, name in KNOWN_RENAMED_MIGRATIONS:
        _record(app, name)
    assert unknown_applied_migrations(connection) == []


def test_known_renames_are_true_renames() -> None:
    # Each entry is gone from disk under its old name and present under a new
    # number with the same name; anything else would hide a real difference.
    from django.db.migrations.loader import MigrationLoader

    on_disk = set(
        MigrationLoader(connection, ignore_no_migrations=True).disk_migrations
    )
    for app, name in KNOWN_RENAMED_MIGRATIONS:
        assert (app, name) not in on_disk
        rest = name.partition("_")[2]
        renamed = [
            other
            for disk_app, other in on_disk
            if disk_app == app and other != name and other.partition("_")[2] == rest
        ]
        assert renamed, f"{app}.{name} has no renamed file on disk"
