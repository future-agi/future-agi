"""Forward migration ensuring RlEvaluation and RlSession rolling-deploy columns
have their PostgreSQL DEFAULTs on databases that applied 0172/0173 before
db_default was added."""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_rl_evaluation",
        "postgres:simulate_harness_rl_session",
    ],
    "mitigation": (
        "Metadata-only ALTER TABLE ... ALTER COLUMN ... SET DEFAULT catalog "
        "writes on simulate_rl_evaluation (auto_started) and "
        "simulate_harness_rl_session (7 rolling-deploy columns): O(1), no table "
        "rewrite, no row scan, idempotent on re-run, reverse_sql is RunSQL.noop."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12626#discussion_r4968661272",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0189_merge_0188_rl_metering_and_0188_sdk_prompt_lineage"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
            ALTER TABLE "simulate_rl_evaluation"
                ALTER COLUMN "auto_started" SET DEFAULT false;
            ALTER TABLE "simulate_harness_rl_session"
                ALTER COLUMN "checkpoint" SET DEFAULT '',
                ALTER COLUMN "first_message" SET DEFAULT '',
                ALTER COLUMN "log_error_count" SET DEFAULT 0,
                ALTER COLUMN "log_key" SET DEFAULT '',
                ALTER COLUMN "log_truncated" SET DEFAULT false,
                ALTER COLUMN "moves_truncated" SET DEFAULT false,
                ALTER COLUMN "speech_tool" SET DEFAULT '';
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
