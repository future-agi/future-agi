# Generated cleanly for OAuth Connected Accounts separate model stores.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0031_account_pool_persistence"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccaccountpoolrecord",
            name="discovered_models",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="agentccaccountpoolrecord",
            name="models_verified",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="agentccaccountpoolrecord",
            name="user_models",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
