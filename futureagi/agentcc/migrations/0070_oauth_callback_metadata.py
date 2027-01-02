from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0069_upstream_client_secret"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccmcpcredential",
            name="oauth_metadata",
            field=models.JSONField(blank=True, db_default={}, default=dict),
        ),
    ]
