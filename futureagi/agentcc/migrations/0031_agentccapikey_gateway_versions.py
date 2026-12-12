from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0030_guardrail_policy_runs_on_gateway"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccapikey",
            name="sync_version",
            field=models.BigIntegerField(default=1, db_default=1),
        ),
        migrations.AddField(
            model_name="agentccapikey",
            name="gateway_notified_version",
            field=models.BigIntegerField(default=0, db_default=0),
        ),
    ]
