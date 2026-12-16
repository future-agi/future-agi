"""Refuse to migrate a database that a non-ancestor build already migrated.

A database moved to another release line, or back to an older build, carries
rows in django_migrations for migrations this build does not have. ``migrate``
then reports "No migrations to apply" and later steps fail on a schema this
build does not understand. Bootstrap checks first and stops with a message
that says what to do.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

OVERRIDE_ENV = "FI_ALLOW_UNKNOWN_MIGRATIONS"
_TRUTHY = {"1", "true", "yes", "on"}

# True renames only: migrations renamed on dev after some databases applied
# them under the old name. The renamed file holds the same operations (only its
# number and dependency changed), so the old row is not a sign of a
# non-ancestor build. model_hub 0113_backfill_eval_version_is_default became
# 0114_backfill_eval_version_is_default.
KNOWN_RENAMED_MIGRATIONS = frozenset(
    {
        ("model_hub", "0113_backfill_eval_version_is_default"),
    }
)


def override_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(OVERRIDE_ENV, "")).strip().lower() in _TRUTHY


def unknown_applied_migrations(connection) -> list[tuple[str, str]]:
    """(app, name) rows applied in the database that this build does not know.

    Only apps that ship migrations in this build are checked, so rows left by
    an app this image does not install (an optional edition app) are ignored.
    A migration a squash on disk replaces counts as known.
    """
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.recorder import MigrationRecorder

    recorder = MigrationRecorder(connection)
    if not recorder.has_table():
        return []
    applied = set(recorder.applied_migrations())
    if not applied:
        return []

    loader = MigrationLoader(connection, ignore_no_migrations=True)
    known = set(loader.disk_migrations)
    for migration in loader.disk_migrations.values():
        known.update(migration.replaces or ())
    apps = {app for app, _ in loader.disk_migrations}
    return sorted(
        key
        for key in applied
        if key[0] in apps and key not in known and key not in KNOWN_RENAMED_MIGRATIONS
    )


def check_migration_history(
    connection, env: Mapping[str, str] | None = None
) -> tuple[str | None, list[tuple[str, str]]]:
    """Return (refusal message or None, unknown rows).

    The message is None when nothing is unknown or the override is set; the
    caller logs the rows in the override case.
    """
    unknown = unknown_applied_migrations(connection)
    if not unknown or override_enabled(env):
        return None, unknown
    apps = sorted({app for app, _ in unknown})
    sample = ", ".join(f"{app}.{name}" for app, name in unknown[:10])
    more = f" and {len(unknown) - 10} more" if len(unknown) > 10 else ""
    return (
        f"Unknown applied Django migrations: the database has {len(unknown)} "
        f"applied migration(s) in {len(apps)} app(s) that this build does not "
        f"have ({sample}{more}). It was migrated by another release line or a "
        "newer build. Nothing was changed. Restore the database backup taken "
        "before the upgrade, or install the build that created these "
        f"migrations. Set {OVERRIDE_ENV}=1 only if you have reconciled the "
        "schema yourself."
    ), unknown
