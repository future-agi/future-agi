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

from django.core.management.commands.migrate import Command as DjangoMigrateCommand

from tfc.migration_database import migration_execution_scope


class Command(DjangoMigrateCommand):
    """Scoped ``migrate`` command preserving stock Django CLI & signals."""

    def handle(self, *args, **options):
        with migration_execution_scope(options.get("database")):
            return super().handle(*args, **options)
