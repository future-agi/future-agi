from django.db import migrations, models

TABLES = {
    "accounts_user": "id",
    "accounts_organization": "id",
    "accounts_workspace": "organization_id",
    "accounts_organization_membership": "user_id",
    "accounts_workspacemembership": "user_id",
}


def install(apps, schema_editor):
    for table, field in TABLES.items():
        schema_editor.execute(f"""
            CREATE FUNCTION {table}_scope_changed() RETURNS trigger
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
            CREATE TRIGGER auth_scope_changed AFTER INSERT OR UPDATE OR DELETE
            ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_scope_changed();
        """)
    schema_editor.execute("""
        INSERT INTO accounts_authscoperevision (subject, revision)
        SELECT id, gen_random_uuid()
        FROM (SELECT id FROM accounts_user UNION SELECT id FROM accounts_organization) subjects
        ON CONFLICT (subject) DO NOTHING
    """)


def uninstall(apps, schema_editor):
    for table in TABLES:
        schema_editor.execute(f"DROP TRIGGER auth_scope_changed ON {table}")
        schema_editor.execute(f"DROP FUNCTION {table}_scope_changed()")


class Migration(migrations.Migration):
    dependencies = [("accounts", "0040_invited_by_and_user_organization_set_null")]
    operations = [
        migrations.CreateModel(
            name="AuthScopeRevision",
            fields=[
                ("subject", models.UUIDField(primary_key=True, serialize=False)),
                ("revision", models.UUIDField()),
            ],
        ),
        migrations.RunPython(install, uninstall),
    ]
