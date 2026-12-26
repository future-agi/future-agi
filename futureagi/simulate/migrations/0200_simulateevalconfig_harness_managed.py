from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0199_backfill_harness_release_workspace"),
    ]

    operations = [
        migrations.AddField(
            model_name="simulateevalconfig",
            name="harness_managed",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
