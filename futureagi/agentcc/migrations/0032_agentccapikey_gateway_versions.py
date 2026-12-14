from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0031_agentcc_api_key_live_partial_index"),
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
