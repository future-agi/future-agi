from django.db import migrations


def _backfill(apps, schema_editor):
    # Deliberately no-op during migrate. Score identity resolution is an
    # operator-run, resumable command and must never make a PG deploy depend on
    # analytics storage availability. Run backfill_score_tracer_project after
    # TrajectDB is healthy when denormalized values are needed.
    return None


def _noop(apps, schema_editor):
    # Irreversible data backfill; nothing to undo (leaves values in place).
    pass


class Migration(migrations.Migration):
    # Batched, streamed backfill — not a single transaction.
    atomic = False

    dependencies = [
        ('model_hub', '0119_score_tracer_project_index_concurrent'),
    ]

    operations = [
        migrations.RunPython(_backfill, _noop),
    ]
