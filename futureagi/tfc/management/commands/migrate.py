"""Wrap Django's migrate command with the non-ancestor migration guard (OME-2633)."""

from __future__ import annotations

from django.core.management.commands.migrate import Command as DjangoMigrateCommand
from django.db import connections

from tfc.migration_guard import assert_ancestor_migration_history


class Command(DjangoMigrateCommand):
    """Refuse running migrate on a database migrated by a non-ancestor build."""

    def handle(self, *args, **options):
        database = options.get("database", "default")
        if not options.get("plan"):
            assert_ancestor_migration_history(connections[database])
        return super().handle(*args, **options)
