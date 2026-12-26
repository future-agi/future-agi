"""Forward migration ensuring MCPConnector.credential_generation has its PostgreSQL
DEFAULT 0 on databases that applied 0011 before db_default was added."""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:falcon_ai_mcpconnector"],
    "mitigation": (
        "Single metadata-only ALTER TABLE falcon_ai_mcpconnector ALTER COLUMN "
        "credential_generation SET DEFAULT 0 catalog write (O(1), no table "
        "rewrite, no row scan). Idempotent on databases that already hold the "
        "default; reverse_sql is RunSQL.noop so rollbacks keep the DB default."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12626#discussion_r4968661272",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("falcon_ai", "0012_mcpconnector_oauth_initiated_by"),
    ]

    operations = [
        migrations.RunSQL(
            sql='ALTER TABLE "falcon_ai_mcpconnector" ALTER COLUMN "credential_generation" SET DEFAULT 0;',
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
