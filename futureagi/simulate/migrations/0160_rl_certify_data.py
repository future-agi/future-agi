from django.db import migrations, models


class Migration(migrations.Migration):
    """Three nullable JSON fields for eager RL unserved filtering and pre-session tools.

    No existing row is read or backfilled; legacy bundles and locks keep the lazy Redis
    path. Reversible: unapplying is optional because older code ignores these columns.
    """

    dependencies = [
        ("simulate", "0159_rl_evaluation"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnessassembledbundle",
            name="rl_certify_data",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="harnesslockedversion",
            name="rl_published_tools",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="harnesslockedversion",
            name="rl_unserved",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
