"""Guard against running migrations on a database from a non-ancestor build (OME-2633)."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from django.conf import settings
from django.core.management.base import CommandError
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

logger = logging.getLogger(__name__)

OVERRIDE_ENV = "FI_ALLOW_UNKNOWN_MIGRATIONS"
_TRUTHY = {"1", "true", "yes", "on"}


def _is_override_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(OVERRIDE_ENV, "")).strip().lower() in _TRUTHY


def find_unknown_applied_migrations(connection) -> list[tuple[str, str]]:
    """Return sorted (app, migration) rows applied in DB but missing from disk."""
    recorder = MigrationRecorder(connection)
    if not recorder.has_table():
        return []

    applied = set(recorder.applied_migrations().keys())
    if not applied:
        return []

    loader = MigrationLoader(connection, load=True, ignore_no_migrations=True)
    disk = set(loader.disk_migrations.keys())
    disabled_apps = {
        app
        for app, module in getattr(settings, "MIGRATION_MODULES", {}).items()
        if module is None
    }
    installed_migrated_apps = {app for app, _ in disk}

    unknown = [
        (app, name)
        for app, name in applied
        if app in installed_migrated_apps
        and app not in disabled_apps
        and (app, name) not in disk
    ]
    return sorted(unknown)


def assert_ancestor_migration_history(
    connection, *, env: Mapping[str, str] | None = None
) -> None:
    """Refuse migrating a database carrying unknown applied migrations."""
    unknown = find_unknown_applied_migrations(connection)
    if not unknown:
        return

    sample = ", ".join(f"{app}.{name}" for app, name in unknown[:10])
    extra = f" (+{len(unknown) - 10} more)" if len(unknown) > 10 else ""
    apps = sorted({app for app, _ in unknown})

    if _is_override_enabled(env):
        logger.warning(
            "non_ancestor_migrations_override_enabled count=%d apps=%s sample=%s",
            len(unknown),
            ",".join(apps),
            sample,
        )
        return

    raise CommandError(
        f"Unknown applied Django migrations detected ({len(unknown)} across "
        f"{len(apps)} app(s): {sample}{extra}). This database was migrated by a "
        "newer or non-ancestor build/branch. Refusing to continue so the schema is "
        "not left in a broken hybrid state. Restore your pre-upgrade database backup "
        "or switch to the build line that created these migrations, or set "
        f"{OVERRIDE_ENV}=1 to bypass intentionally."
    )
