from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0047_ledgerservicecredential_auto_bind_orgs"),
    ]

    operations = [
        migrations.AddField(
            model_name="managedcreditaccount",
            name="last_credit_micros",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="managedcreditaccount",
            name="low_balance_alert_enabled",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="managedcreditaccount",
            name="low_balance_alerted",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
