"""Idempotent schema transition helpers for pre-squash omega_hub databases."""

from __future__ import annotations

from django.db import DEFAULT_DB_ALIAS, connections


def ensure_checker_presence_table(*, using: str = DEFAULT_DB_ALIAS) -> bool:
    """Create omega_hub_checker_presence if absent after upgrading from pre-0006 chains.

    Returns True when the table was created, False when it already existed.
    """
    from omega_hub.models import CheckerPresence

    conn = connections[using]
    table_name = CheckerPresence._meta.db_table
    if table_name in conn.introspection.table_names():
        return False
    with conn.schema_editor() as editor:
        editor.create_model(CheckerPresence)
    return True


def ensure_checker_presence_after_migrate(
    sender, using: str = DEFAULT_DB_ALIAS, **kwargs
) -> None:
    """post_migrate hook ensuring CheckerPresence exists on upgraded release DBs."""
    ensure_checker_presence_table(using=using)
