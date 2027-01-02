# Adds nullable interactive_amr on accounts_auth_token and nullable reason on
# accounts_sso_step_up_state. Both are metadata-only nullable column additions
# with no default and no data rewrite.
# Rollback: migrate accounts 0053 drops both nullable columns.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0053_blockedemaildomain"),
    ]

    operations = [
        migrations.AddField(
            model_name="authtoken",
            name="interactive_amr",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="ssostepupstate",
            name="reason",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
