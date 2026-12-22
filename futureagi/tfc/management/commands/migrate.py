"""Keep ``manage.py migrate`` on its target database alias throughout the run.

Django's stock ``migrate`` command passes ``--database`` to
``MigrationExecutor`` and ``emit_post_migrate_signal``, but unqualified ORM
calls, ``transaction.atomic()`` blocks, raw ``django.db.connection`` usage,
and ``post_migrate`` receivers inside released migrations still resolve
``default`` (or ``replica`` via ``ReadReplicaRouter``). Wrapping ``handle()``
in ``migration_execution_scope`` ensures the entire command lifecycle stays
on the selected writable alias (``default`` or ``default_direct``) while
preserving stock CLI flags and ``emit_post_migrate_signal`` patching.
"""

from __future__ import annotations

import os

from django.conf import settings
from django.core.management.commands.migrate import Command as DjangoMigrateCommand
from django.db import DEFAULT_DB_ALIAS

from tfc.migration_database import migration_execution_scope


def preferred_migration_database() -> str:
    """Return ``default_direct`` when ``PG_DIRECT_HOST`` configures a direct alias.

    When PgBouncer sits in front of Postgres, ``PG_DIRECT_HOST`` registers the
    unpooled ``default_direct`` alias with a connection-level ``lock_timeout``
    (``PG_MIGRATION_LOCK_TIMEOUT_MS``, default 20000 ms) so both atomic DDL and
    non-atomic ``CREATE INDEX CONCURRENTLY`` migrations bypass PgBouncer and
    never stall live traffic behind unbounded lock waits.
    """
    if (
        os.environ.get("PG_DIRECT_HOST", "").strip()
        and "default_direct" in settings.DATABASES
    ):
        return "default_direct"
    return DEFAULT_DB_ALIAS


class Command(DjangoMigrateCommand):
    """Scoped ``migrate`` command preserving stock Django CLI & signals."""

    def add_arguments(self, parser):
        super().add_arguments(parser)
        default_db = preferred_migration_database()
        for action in parser._actions:
            if action.dest == "database":
                action.default = default_db
                break

    def handle(self, *args, **options):
        database = options.get("database") or preferred_migration_database()
        options["database"] = database
        with migration_execution_scope(database):
            return super().handle(*args, **options)
