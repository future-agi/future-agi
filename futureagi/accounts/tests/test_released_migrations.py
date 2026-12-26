"""Migrations that a stable release ships stay in the migration graph.

A database updated from a release keeps every migration that release applied.
If this tree lacks one, the update refuses at its first check: the target's
migration loader finds an applied migration it does not know. v1.67.0 ships
the first launch waitlist migration below and v1.68.0 ships both.

Do not squash these into one migration. A squash sets ``replaces``, and the
update's first check refuses any migration that has it
(``scripts/update_rehearsal_shipping.py``), so the failure is on purpose.
"""

from django.db.migrations.loader import MigrationLoader

RELEASED_WAITLIST_MIGRATIONS = [
    ("accounts", "0039_launch_waitlist"),
    ("accounts", "0044_merge_0039_launch_waitlist_and_0043"),
]


def test_the_released_waitlist_migrations_are_in_the_graph():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    missing = [
        key for key in RELEASED_WAITLIST_MIGRATIONS if key not in loader.graph.nodes
    ]
    assert missing == []


def test_accounts_has_one_leaf_migration():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    assert len(loader.graph.leaf_nodes("accounts")) == 1
