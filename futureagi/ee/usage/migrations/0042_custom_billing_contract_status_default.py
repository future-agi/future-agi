from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0041_custom_billing_contract_lock_defaults"),
    ]

    operations = [
        migrations.AlterField(
            model_name="organizationbillingcontract",
            name="status",
            field=models.CharField(
                choices=[
                    ("active", "Active"),
                    ("pending_payment", "Pending Payment"),
                    ("paused", "Paused"),
                    ("expired", "Expired"),
                    ("canceled", "Canceled"),
                ],
                db_index=True,
                default="pending_payment",
                max_length=24,
            ),
        ),
    ]
