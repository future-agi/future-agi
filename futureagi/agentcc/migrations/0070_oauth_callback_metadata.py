from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("agentcc", "0069_upstream_client_secret"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccmcpconnectstate",
            name="callback_metadata",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="agentccmcpcredential",
            name="oauth_metadata",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
