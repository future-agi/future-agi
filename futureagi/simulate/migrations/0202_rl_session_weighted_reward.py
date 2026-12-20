from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0201_backfill_simulateevalconfig_harness_managed"),
    ]

    operations = [
        migrations.AddField(
            model_name="rlsession",
            name="weighted_reward",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
    ]
