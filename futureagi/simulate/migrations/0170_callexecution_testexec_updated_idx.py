from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

INDEX = "idx_callexec_testexec_upd"

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index", "data_migration"],
    "tables": ["postgres:simulate_call_execution"],
    "mitigation": (
        "Non-atomic migration that adds one btree index (test_execution_id, updated_at "
        "DESC) on simulate_call_execution with CREATE INDEX CONCURRENTLY. It takes "
        "a SHARE UPDATE EXCLUSIVE lock, so reads and writes continue, and each "
        "phase waits for older open transactions, so a long transaction delays "
        "it. The build scans the table twice, so on a large table it runs for "
        "minutes and adds index-sized disk and WAL. An interrupted build leaves "
        "an INVALID index of this name, and a build that finished before the "
        "migration was recorded leaves a valid one; either would fail a rerun on "
        "the name, so the migration first runs DROP INDEX CONCURRENTLY IF EXISTS "
        "on this name only, then builds it. No rows are read or written. Reverse "
        "drops the index concurrently."
    ),
    "reviewer": "PENDING",
    "review": "",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0169_alter_agentfixrun_state"),
    ]

    operations = [
        migrations.RunSQL(
            f'DROP INDEX CONCURRENTLY IF EXISTS "{INDEX}"',
            migrations.RunSQL.noop,
        ),
        AddIndexConcurrently(
            model_name="callexecution",
            index=models.Index(fields=["test_execution", "-updated_at"], name=INDEX),
        ),
    ]
