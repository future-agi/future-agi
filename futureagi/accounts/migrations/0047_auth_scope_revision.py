from time import sleep

from django.db import OperationalError, migrations, models, transaction
from psycopg.errors import DeadlockDetected, LockNotAvailable

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_authscoperevision",
        "postgres:accounts_user",
        "postgres:accounts_organization",
        "postgres:accounts_workspace",
        "postgres:accounts_organization_membership",
        "postgres:accounts_workspacemembership",
    ],
    "mitigation": (
        "Create the revision table if absent. Install each table's trigger in "
        "a separate transaction with a 500ms lock timeout. Retry lock timeouts "
        "and deadlocks twice with a one-second delay. After all trigger locks "
        "are released, backfill user and organization IDs in one statement, "
        "preserving existing revisions on conflict. Reruns replace triggers. "
        "Reversal drops the triggers and functions before dropping the revision table. "
        "Runtime caveat: each trigger upserts the subject's revision row and holds "
        "that row lock until commit, so two transactions that change two users' "
        "organization memberships in opposite order can deadlock (Postgres aborts "
        "one), and writes to workspaces in one organization queue on that "
        "organization's revision row. No per-request path writes these tables; "
        "only admin and bulk flows are affected and should retry on deadlock."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/10676#discussion_r4960663386",
    "large_volume_rehearsal": True,
}

TABLES = {
    "accounts_user": "id",
    "accounts_organization": "id",
    "accounts_workspace": "organization_id",
    "accounts_organization_membership": "user_id",
    "accounts_workspacemembership": "user_id",
}


def execute_trigger_ddl(schema_editor, sql):
    for attempt in range(3):
        try:
            with transaction.atomic(using=schema_editor.connection.alias):
                schema_editor.execute("SET LOCAL lock_timeout = '500ms'")
                schema_editor.execute(sql)
            return
        except OperationalError as exc:
            if attempt == 2 or not isinstance(
                exc.__cause__, (LockNotAvailable, DeadlockDetected)
            ):
                raise
            sleep(1)


def install(apps, schema_editor):
    for table, field in TABLES.items():
        execute_trigger_ddl(
            schema_editor,
            f"""
            CREATE OR REPLACE FUNCTION {table}_scope_changed() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO accounts_authscoperevision (subject, revision)
                SELECT subject, gen_random_uuid() FROM (
                    SELECT OLD.{field} AS subject UNION SELECT NEW.{field}
                ) affected WHERE subject IS NOT NULL ORDER BY subject
                ON CONFLICT (subject) DO UPDATE SET revision = EXCLUDED.revision;
                RETURN NULL;
            END;
            $$;
            DROP TRIGGER IF EXISTS auth_scope_changed ON {table};
            CREATE TRIGGER auth_scope_changed AFTER INSERT OR UPDATE OR DELETE
            ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_scope_changed();
        """,
        )
    schema_editor.execute("""
        INSERT INTO accounts_authscoperevision (subject, revision)
        SELECT id, gen_random_uuid()
        FROM (SELECT id FROM accounts_user UNION SELECT id FROM accounts_organization) subjects
        ON CONFLICT (subject) DO NOTHING
    """)


def uninstall(apps, schema_editor):
    for table in TABLES:
        execute_trigger_ddl(
            schema_editor,
            f"""
            DROP TRIGGER IF EXISTS auth_scope_changed ON {table};
            DROP FUNCTION IF EXISTS {table}_scope_changed();
        """,
        )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("accounts", "0046_merge_0045_interactive_auth_and_orgapikey_seal")]
    operations = [
        migrations.RunSQL(
            "CREATE TABLE IF NOT EXISTS accounts_authscoperevision "
            "(subject uuid PRIMARY KEY, revision uuid NOT NULL)",
            "DROP TABLE IF EXISTS accounts_authscoperevision",
            state_operations=[
                migrations.CreateModel(
                    name="AuthScopeRevision",
                    fields=[
                        (
                            "subject",
                            models.UUIDField(primary_key=True, serialize=False),
                        ),
                        ("revision", models.UUIDField()),
                    ],
                )
            ],
        ),
        migrations.RunPython(install, uninstall),
    ]
