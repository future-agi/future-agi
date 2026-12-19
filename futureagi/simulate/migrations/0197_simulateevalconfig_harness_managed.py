from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0196_sandboxslot_released_owner_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="simulateevalconfig",
            name="harness_managed",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
