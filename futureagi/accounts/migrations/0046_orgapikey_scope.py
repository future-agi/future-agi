"""Add ``OrgApiKey.scope``: what an API key may do. Schema only.

Every existing key becomes ``full`` (acts as the person who made it), so no key
changes behaviour. ``observe:read`` keys are made only by an explicit create or
edit (accounts/key_scopes.py).

Lock: ``ADD COLUMN ... DEFAULT 'full' NOT NULL`` changes only the catalog on
PostgreSQL 11 and later: no row is rewritten. As in 0026, the ALTER runs alone in
its own transaction with ``lock_timeout`` 5 s and commits as it returns (the
migration is non-atomic), so the table's ACCESS EXCLUSIVE lock is not held while
Django records the migration. If the lock is not granted in 5 s the migration
stops having changed nothing and can be run again; ``IF NOT EXISTS`` (and
``IF EXISTS`` in reverse) keeps it re-runnable.

The column keeps its database DEFAULT 'full' (db_default): a pod of the previous
release inserting a key while the deploy rolls makes a full key, as before. The
collector reads the column through ``to_jsonb`` and treats a missing one as
full, so either side can roll out first.

Reverse: drops the column.
"""

from django.db import migrations, models, transaction

from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration", "not_null"],
    "tables": [
        "postgres:accounts_orgapikey",
    ],
    "mitigation": (
        "One ALTER TABLE adds the column with DEFAULT 'full' NOT NULL: a "
        "catalog-only change on PostgreSQL 11 and later, no row rewritten, every "
        "existing key full. It runs alone in its own transaction with "
        "lock_timeout 5s and commits as the statement returns (the migration is "
        "non-atomic). If the lock is not granted in 5 s the migration stops having "
        "changed nothing and is run again. IF NOT EXISTS makes it re-runnable. The "
        "column keeps a database default so pods of the previous release can "
        "still insert keys during the roll. Reverse drops the column."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}

_BOUND_THE_LOCK_WAIT = "SET LOCAL lock_timeout = '5s'"
_ADD_COLUMN = """
ALTER TABLE "accounts_orgapikey"
    ADD COLUMN IF NOT EXISTS "scope" varchar(32) DEFAULT 'full' NOT NULL
"""
_DROP_COLUMN = """
ALTER TABLE "accounts_orgapikey"
    DROP COLUMN IF EXISTS "scope" CASCADE
"""


def _alone_in_a_transaction(schema_editor, statement):
    """``statement`` with the lock bound, committed as soon as it returns."""
    with transaction.atomic(using=schema_editor.connection.alias):
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(_BOUND_THE_LOCK_WAIT)
            cursor.execute(statement)


def add_column(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        _alone_in_a_transaction(schema_editor, _ADD_COLUMN)


def drop_column(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        _alone_in_a_transaction(schema_editor, _DROP_COLUMN)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0045_org_membership_for_signed_in_users"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(add_column, drop_column)],
            state_operations=[
                migrations.AddField(
                    model_name="orgapikey",
                    name="scope",
                    field=models.CharField(
                        choices=[
                            ("full", "Full access"),
                            ("observe:read", "Read-only (Observe)"),
                        ],
                        db_default="full",
                        default="full",
                        help_text=(
                            "What the key may do. 'full' (default) acts as the"
                            " person who made it; 'observe:read' only reads"
                            " traces, runs and threads through the public"
                            " Observe query API and is refused by every other"
                            " call."
                        ),
                        max_length=32,
                    ),
                ),
            ],
        ),
    ]
