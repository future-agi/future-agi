# Generated manually; verified with manage.py makemigrations --check

from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null"],
    "tables": ["postgres:simulate_harness_image_world_inspection"],
    "mitigation": (
        "Adds artifact_sources as NOT NULL with a constant {} default, which "
        "PostgreSQL 11+ stores in the catalog without rewriting rows; ADD COLUMN "
        "takes a brief ACCESS EXCLUSIVE lock. Django drops the column default, so "
        "an insert from v1.67.0 code fails until 0174, later in the same release, "
        "sets a permanent database default. After 0174, older code can insert "
        "again, including after a rollback."
    ),
    "reviewer": "KarthikAvinashFI",
    "review": "https://github.com/future-agi/future-agi/pull/11451#discussion_r4937500768",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0165_alter_harnessimageworldinspection_runtime"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessimageworldinspection",
            name="artifact_sources",
            field=models.JSONField(default=dict),
        ),
    ]
