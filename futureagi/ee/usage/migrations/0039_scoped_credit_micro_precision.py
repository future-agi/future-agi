from decimal import Decimal

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0038_custom_billing_contracts_and_scoped_credits"),
    ]

    operations = [
        migrations.AlterField(
            model_name="scopedcreditgrant",
            name="remaining_balance_usd",
            field=models.DecimalField(
                decimal_places=6,
                default=Decimal("0.00"),
                max_digits=14,
                validators=[django.core.validators.MinValueValidator(Decimal("0.00"))],
            ),
        ),
        migrations.AlterField(
            model_name="scopedcreditledgerentry",
            name="amount_usd",
            field=models.DecimalField(decimal_places=6, max_digits=14),
        ),
        migrations.AlterField(
            model_name="scopedcreditledgerentry",
            name="balance_after_usd",
            field=models.DecimalField(decimal_places=6, max_digits=14),
        ),
    ]
