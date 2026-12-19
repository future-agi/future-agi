from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0197_agent_definition_org_updated_idx"),
    ]

    operations = [
        migrations.AddField(
            model_name="simulateevalconfig",
            name="harness_managed",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
