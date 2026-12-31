"""Tell rows an earlier version wrote from rows written after an upgrade.

The time this install applied a migration is the time it was upgraded. A fresh
install applies every migration before its first row, so no row there is older.
"""

from datetime import datetime

from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations.recorder import MigrationRecorder

# Only times that were found: a process can start before the migration runs.
_applied: dict[tuple[str, str, str], datetime] = {}


def migration_applied_at(app, name, using=DEFAULT_DB_ALIAS) -> datetime | None:
    """When this install applied ``app.name``, or None without a record of it."""
    key = (using, app, name)
    applied = _applied.get(key)
    if applied is None:
        recorder = MigrationRecorder(connections[using])
        record = recorder.applied_migrations().get((app, name))
        if record is None:
            return None
        applied = _applied[key] = record.applied
    return applied


def created_before_migration(created_at, app, name, using=DEFAULT_DB_ALIAS) -> bool:
    """True when ``created_at`` is before this install applied ``app.name``.

    False for a row that is not saved yet and for a migration this install has
    no record of.
    """
    if not isinstance(created_at, datetime):
        return False
    applied = migration_applied_at(app, name, using)
    return applied is not None and created_at < applied
