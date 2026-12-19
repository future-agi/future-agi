"""Forward migration ensuring AgentccAPIKey.metadata_enforcement has its PostgreSQL
DEFAULT 'off' on databases that applied 0031 before db_default was added."""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:agentcc_api_key"],
    "mitigation": (
        "Single metadata-only ALTER TABLE agentcc_api_key ALTER COLUMN "
        "metadata_enforcement SET DEFAULT 'off' catalog write (O(1), no table "
        "rewrite, no row scan). Idempotent on databases that already hold the "
        "default; reverse_sql is RunSQL.noop so rollbacks keep the DB default."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12626#discussion_r4968661272",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0041_merge_0037_20261215_1819_and_0040"),
    ]

    operations = [
        migrations.RunSQL(
            sql='ALTER TABLE "agentcc_api_key" ALTER COLUMN "metadata_enforcement" SET DEFAULT \'off\';',
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
