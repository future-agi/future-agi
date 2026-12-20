from django.db import migrations, models


class Migration(migrations.Migration):
    """Database defaults for two NOT NULL columns added without one.

    0163 and 0166 added HostedHarnessScenario.surface_kind and
    HarnessImageWorldInspection.artifact_sources as NOT NULL with only a
    Python default. A build from before them inserts rows without these
    columns during a rollout and after a rollback, since migrations are never
    reverted, and the insert fails. Each default equals the field's existing
    default, and setting one is a catalog-only change.
    """

    dependencies = [
        ("simulate", "0173_hostedharnessattempt_uploaded_artifact_bytes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="hostedharnessscenario",
            name="surface_kind",
            field=models.CharField(
                blank=True, db_default="", db_index=True, default="", max_length=16
            ),
        ),
        migrations.AlterField(
            model_name="harnessimageworldinspection",
            name="artifact_sources",
            field=models.JSONField(db_default={}, default=dict),
        ),
    ]
