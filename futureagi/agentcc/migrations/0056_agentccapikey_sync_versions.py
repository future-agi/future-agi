from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0055_agentcc_managed_upstream_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccapikey",
            name="sync_version",
            field=models.BigIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="agentccapikey",
            name="gateway_notified_version",
            field=models.BigIntegerField(db_default=0, default=0),
        ),
    ]
