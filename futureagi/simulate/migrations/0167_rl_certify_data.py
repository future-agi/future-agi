from django.db import migrations, models


class Migration(migrations.Migration):
    """Two nullable JSON fields for eager RL unserved filtering and pre-session tools.

    No existing row is read or backfilled; legacy bundles and locks keep the lazy Redis
    path. Reversible: unapplying is optional because older code ignores these columns.
    """

    dependencies = [
        ("simulate", "0166_harnessimageworldinspection_artifact_sources"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessassembledbundle",
            name="rl_certify_data",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="harnesslockedversion",
            name="rl_unserved",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
